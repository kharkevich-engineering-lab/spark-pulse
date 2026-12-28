"""Getting an agent onto a node, and giving it an identity. §3.1, in order.

SSH's only job here is bootstrap and recovery. Once an agent is enrolled every
container operation goes over the agent's own stream; SSH survives because it
is the channel that still works when the agent does not, which is what
:mod:`spark_pulse.agent.doctor` uses it for.

The sequence is §3.1's, and each step is here because skipping it costs
something specific:

1. **Reach the node and show its host key fingerprint.** Before any secret
   moves. The confirmed key is then pinned for the session that follows, so
   what the operator approved is what we talk to.
2. **A key, or a password — never a shared private key.** An operator-supplied
   key is used as-is. Otherwise the control plane generates one ed25519 pair,
   keeps the private half forever, and pushes only the public half. NVIDIA's
   ``discover-sparks`` copies one *private* key to every node, so one
   compromised Spark is a key to all of them; that is the single thing §3.1
   says not to carry forward.
3. **The password is used once, in process.** No ``sshpass``, no argv, no file,
   no log line. It is a Python string that exists for the length of the
   install.
4. **Install the public key, then prove passwordless SSH works** on a fresh
   connection carrying no password at all, before anything else is attempted.
5. **Probe, then install as the login user.** The default on this hardware
   turns out to need no root whatsoever: the login user is in ``docker`` and
   lingering is on, so a ``systemctl --user`` unit is a complete installation
   with zero ``sudo`` calls. Root is the unusual case, not the assumed one —
   and none of this is assumed, it is measured
   (:mod:`spark_pulse.agent.bootstrap_probe`). The install itself is not done
   from here: the agent binary is uploaded, held to its digest, and its own
   ``install --json`` writes the release, the unit and any sudoers drop-ins
   (``sudo`` only for those, the password on its stdin) and starts the unit;
   this side reads the report. Nothing on the node is rendered in Python.
6. **Detect an existing identity and converge, or refuse loudly.** k0s silently
   ignores the token when a config exists, which is why re-enrolment there
   needs a full reset. An identity this control plane already knows is kept and
   reused; one it does not is refused by name, with the two commands that
   resolve it.
7. **Mint, hand over, verify, invalidate.** A single-use ten-minute token
   scoped to this node's name, delivered as a 0600 file the node reads and the
   installer then shreds — never as an argument, where ``ps`` would show it.
   The enrolment listener is opened only for the duration of the install.

What the operator gives up is reported rather than silently accepted: a node
where lingering cannot be enabled still gets a working agent, and the report
says it will stop at logout instead of leaving someone to discover that.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
import uuid
from collections.abc import Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from spark_pulse.agent import agent_render
from spark_pulse.agent.bootstrap_probe import (
    NodeCapabilities,
    PrivilegedRunner,
    SudoDeclined,
    probe_node,
)
from spark_pulse.agent.bootstrap_transport import (
    AsyncSSHConnector,
    BootstrapError,
    Connector,
    HostKey,
    HostKeyConfirm,
    HostKeyDeclined,
    KeyPair,
    NodeSession,
    RunResult,
    Prompt,
    ROOT_PASSWORD_MESSAGE,
    RootPasswordBootstrap,
    generate_keypair,
    keypair_from_private_pem,
)
from spark_pulse.agent.bundle import (
    ALL_TARGETS,
    VERIFY_COMMAND,
    AgentBundle,
    MissingAgentBinary,
    agent_binary,
    build_bundle,
    bundle_binary,
    helper_binary,
    target_for_machine,
)
from spark_pulse.agent.server import ControlPlaneServer

logger = logging.getLogger(__name__)

__all__ = [
    "AgentInstallation",
    "Concession",
    "ExistingIdentity",
    "InstallPaths",
    "InstallReport",
    "NodeAccess",
    "control_plane_keypair",
    "detect_installation",
    "enrollment_window",
    "install_agent",
    "open_node_session",
    "paths_for",
    "helper_unit_properties",
    "install_sudoers_dropins",
    "reenroll_node",
    "remove_node_and_identity",
    "render_helper_config",
    "render_helper_units",
    "SUDOERS_DROPINS",
    "write_agent_dropins",
    "remove_agent_dropins",
    "render_helper_templates",
    "trust_host_key_for",
    "uninstall_agent_keep_identity",
]

#: The unit's name in both scopes. One name, so an operator debugging a node
#: types the same thing whichever way it was installed.
UNIT_NAME = "spark-pulse-agent.service"

#: The launchd job a Mac runs the agent as (``render::LAUNCHD_LABEL``).
LAUNCHD_LABEL = "com.sparkpulse.agent"

#: How long to wait for the agent to appear in the hub after being started.
CONNECT_TIMEOUT = 90.0

#: How long the listener stays up after the token is seen spent: the same
#: allowance a join gives the answer to leave (``ControlPlaneServer.release_soon``).
ENROL_ANSWER_GRACE = 1.5
#: The agent's installer waits up to 30s for the user's systemd bus and runs
#: several privileged steps; nothing about it is quick on a cold node.
INSTALL_TIMEOUT = 300.0
#: The helper install restarts three sockets and waits for their services.
HELPER_TIMEOUT = 300.0

#: Stopping the unit and removing the tree.
UNINSTALL_TIMEOUT = 120.0


class ExistingIdentity(BootstrapError):
    """The node already holds an identity, and it is not one we can converge on.

    Refusing here is the whole point. §3.1: "the installer must detect an
    existing identity and either converge or refuse loudly. k0s silently
    ignores the token when a config already exists, which is why re-enrollment
    there needs a full reset."
    """

    def __init__(self, message: str, *, node_id: str = "", directory: str = ""):
        super().__init__(message)
        self.node_id = node_id
        self.directory = directory


# ── What the install decided, and what it cost ──────────────────────────────


@dataclass(frozen=True)
class Concession:
    """A capability that could not be obtained, and what it costs the operator.

    Not an error. A node whose lingering cannot be enabled still gets a working
    agent; it just stops when that user logs out, and somebody has to be told
    so rather than discovering it a week later.
    """

    capability: str
    detail: str
    cost: str


@dataclass(frozen=True)
class InstallPaths:
    """Where everything lives, for one scope.

    The identity directory is deliberately *outside* the install root: §3.1's
    "uninstall, keep identity" is exactly "remove the install root and leave
    this alone", and making that true of the filesystem layout means it cannot
    be got wrong by an uninstall that deletes one directory too many.
    """

    scope: str
    install_root: str
    identity_dir: str
    unit_dir: str
    staging: str
    systemctl: str
    unit_name: str = UNIT_NAME
    #: The file's name when it is not the unit's: a launchd job is named by its
    #: label and defined in ``<label>.plist``.
    unit_file: str = ""
    #: What prints a file's SHA-256 first on its line. An older macOS has no
    #: ``sha256sum``.
    digest: str = "sha256sum"
    #: Root's own group, and where its copy of the helper's installer goes.
    root_group: str = "root"
    helper_root_dir: str = "/var/lib/spark-pulse-installer"
    #: What says how the agent's service is, for a person to run.
    status_command: str = ""

    @property
    def unit_path(self) -> str:
        return f"{self.unit_dir}/{self.unit_file or self.unit_name}"


def paths_for(scope: str, caps: NodeCapabilities) -> InstallPaths:
    """The layout for ``scope`` on a node described by ``caps``."""
    if caps.is_mac:
        # The Rust installer's own layout (``render::UserLayout``).
        home = caps.home or f"/Users/{caps.user}"
        data = f"{home}/Library/Application Support/spark-pulse"
        return InstallPaths(
            scope="user",
            install_root=f"{data}/agent",
            identity_dir=f"{data}/agent-identity",
            unit_dir=f"{home}/Library/LaunchAgents",
            staging=f"{home}/Library/Caches/spark-pulse/bootstrap",
            systemctl="launchctl",
            unit_name=LAUNCHD_LABEL,
            unit_file=f"{LAUNCHD_LABEL}.plist",
            digest="shasum -a 256",
            root_group="wheel",
            helper_root_dir="/var/root/spark-pulse-installer",
            status_command=f"launchctl print user/{caps.uid}/{LAUNCHD_LABEL}",
        )
    if scope == "user":
        home = caps.home or f"/home/{caps.user}"
        return InstallPaths(
            scope="user",
            install_root=f"{home}/.local/share/spark-pulse/agent",
            identity_dir=f"{home}/.local/share/spark-pulse/agent-identity",
            unit_dir=f"{home}/.config/systemd/user",
            staging=f"{home}/.cache/spark-pulse/bootstrap",
            systemctl=f"XDG_RUNTIME_DIR=/run/user/{caps.uid} systemctl --user",
        )
    return InstallPaths(
        scope="system",
        install_root="/opt/spark-pulse/agent",
        identity_dir="/var/lib/spark-pulse/agent",
        unit_dir="/etc/systemd/system",
        staging="/tmp/spark-pulse-bootstrap",
        systemctl="systemctl",
    )


@dataclass
class InstallReport:
    """Everything an operator (or the UI) needs to see about one install.

    The probe results are in here on purpose. A node none of us has seen
    behaves in a way that has to be explainable from the report alone, and
    "why did it choose a system unit" is only answerable if what it measured is
    recorded next to what it decided.
    """

    host: str
    username: str
    name: str = ""
    node_id: str = ""
    scope: str = ""
    scope_reason: str = ""
    converged: bool = False
    connected: bool = False
    host_key_fingerprint: str = ""
    public_key_fingerprint: str = ""
    key_generated: bool = False
    used_password: bool = False
    capabilities: dict[str, Any] = field(default_factory=dict)
    privileged_calls: list[dict[str, Any]] = field(default_factory=list)
    concessions: list[Concession] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    bundle: dict[str, Any] = field(default_factory=dict)
    #: The privileged helper's install (#250): ``status`` is ``installed``,
    #: ``unchanged``, ``skipped`` (with ``reason``), ``failed`` or empty when the
    #: caller did not ask. Never a reason for the onboarding to fail.
    helper: dict[str, Any] = field(default_factory=dict)
    unit_path: str = ""
    identity_dir: str = ""

    def note(self, step: str) -> None:
        logger.info("%s: %s", self.host, step)
        self.steps.append(step)

    def concede(self, capability: str, detail: str, cost: str) -> None:
        logger.warning("%s: %s — %s", self.host, detail, cost)
        self.concessions.append(Concession(capability, detail, cost))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["concessions"] = [asdict(c) for c in self.concessions]
        return data


@dataclass(frozen=True)
class NodeAccess:
    """How to reach a node after it has been bootstrapped.

    ``private_key`` of ``None`` means the control plane's own key, which is
    what an install left behind in the node's ``authorized_keys``.
    """

    host: str
    username: str
    port: int = 22
    private_key: bytes | None = None
    host_key: HostKey | None = None


# ── The control plane's own key ─────────────────────────────────────────────


def control_plane_keypair(server: ControlPlaneServer) -> KeyPair:
    """The one keypair this control plane pushes, generated once and kept.

    One key, held here, never sent. Not one key *copied everywhere*, which is
    the arrangement §3.1 exists to avoid.
    """
    from spark_pulse import cluster

    if cluster.ha_mode():
        # Replicas share the one key nodes trust (#310): the database holds it
        # sealed and this replica's file is a rendering of it.
        from spark_pulse.agent import ssh_store

        private_pem, public = ssh_store.materialise_key(server.directory)
        return KeyPair(private_pem, public)
    directory = server.directory / "bootstrap"
    private = directory / "id_ed25519"
    if private.exists():
        return keypair_from_private_pem(private.read_bytes())
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    pair = generate_keypair("spark-pulse-control-plane")
    # 0600 from the moment it exists, never afterwards.
    import os

    handle = os.open(str(private), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "wb") as fh:
        fh.write(pair.private_openssh)
    (directory / "id_ed25519.pub").write_text(pair.public_openssh + "\n")
    return pair


@asynccontextmanager
async def enrollment_window(server: ControlPlaneServer):
    """Open the bootstrap listener for the length of an install, then close it.

    An operator who does not want a token endpoint reachable at all times gets
    that for free: if the listener was already running it is left running, and
    if it was not, it is closed again on the way out.
    """
    await server.window_enter()
    try:
        yield server
    finally:
        # A listener a join token is holding open (#282) is not this install's
        # to close while that hold or a live token remains, and the hold's
        # timer never closes it under an install: the last window out does.
        await server.window_exit()


# ── Sessions ────────────────────────────────────────────────────────────────


async def open_node_session(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None = None,
) -> NodeSession:
    """Connect to an already-bootstrapped node with the control plane's key."""
    connector = connector or AsyncSSHConnector()
    key = access.private_key
    if not key:
        # The keypair is in the database in HA mode: off the event loop.
        keypair = await asyncio.to_thread(control_plane_keypair, server)
        key = keypair.private_openssh
    host_key = access.host_key
    if host_key is None:
        host_key = await connector.host_key(access.host, access.port)
    return await connector.connect(
        access.host,
        access.username,
        port=access.port,
        private_key=key,
        host_key=host_key,
    )


# ── Rendering ───────────────────────────────────────────────────────────────


#: What a username may look like before it is written into a sudoers rule.
#: The portable POSIX set plus the trailing ``$`` a machine account carries.
_POSIX_USERNAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}\$?")


#: Stand-ins for the agent's uid, primary group and home in the helper
#: templates a join bundle carries (#311); the script replaces them with
#: ``sed`` and a test holds the result equal to ``render_helper_units``.
HELPER_SENTINEL_UID = 4294967294
HELPER_SENTINEL_GROUP = "SPARKPULSE_AGENT_GROUP"
HELPER_SENTINEL_HOME = "/SPARKPULSE_AGENT_HOME"


def render_helper_templates() -> dict[str, str]:
    """``helper.toml`` and the helper's four units, for the sentinel agent.

    From :func:`render_helper_units` and :func:`render_helper_config`, so the
    join installer installs what the SSH installer installs.
    """
    return {
        "helper.toml": render_helper_config(HELPER_SENTINEL_UID),
        **render_helper_units(
            HELPER_SENTINEL_UID, HELPER_SENTINEL_GROUP, HELPER_SENTINEL_HOME
        ),
    }


#: Where sudo reads its drop-ins.
SUDOERS_DIR = "/etc/sudoers.d"


@dataclass(frozen=True)
class SudoersDropin:
    """One of the three drop-ins that give an agent the root it needs without
    the agent running as root: the fabric's ``nmcli``, the memory knobs and the
    node clean-ups. The one table both writers read, so a peer's install and the
    control node's cannot disagree about which files exist."""

    name: str
    filename: str
    #: Its noun in a sentence, and what is lost without it (the cost an
    #: installer warning about this drop-in is filed under).
    label: str
    lost: str
    #: What the control node cannot do without it, for a scope that cannot
    #: write one.
    feature: str = ""

    def text(self, user: str, *, sudo_version: str | None = None) -> str:
        """The drop-in for ``user`` as the shipped agent renders it
        (``spark-pulse-agent render sudoers``): the one copy of the rules.
        ``sudo_version`` is the first line of ``sudo -V`` on the machine it is
        for; none means this machine's own, which is right only for a drop-in
        written here. Raises :class:`NotWritable` when that sudo cannot take it."""
        try:
            text = agent_render.sudoers(self.name, user, sudo_version=sudo_version)
        except agent_render.NotWritable:
            raise
        except agent_render.RenderFailed as exc:
            raise BootstrapError(
                f"the agent binary could not render the {self.label} sudoers "
                f"drop-in: {exc}"
            ) from exc
        if text is None:
            raise BootstrapError(
                f"this machine has no agent binary to render the {self.label} "
                "sudoers drop-in with; build or install one "
                "(`./scripts/build-agent.sh`) and try again"
            )
        return text


SUDOERS_DROPINS: tuple[SudoersDropin, ...] = (
    SudoersDropin(
        name="nmcli",
        filename="spark-pulse-agent-nmcli",
        label="nmcli",
        lost="the fabric cannot be configured through this node's agent",
        feature="configuring the fabric",
    ),
    SudoersDropin(
        name="memory",
        filename="spark-pulse-agent-memory",
        label="memory",
        lost="memory cannot be compacted before a run through this node's agent",
        feature="compacting memory before a run",
    ),
    SudoersDropin(
        name="tuning",
        filename="spark-pulse-agent-tuning",
        label="node clean-up",
        lost="the doctor needs the sudo password to apply a node clean-up",
        feature="applying node clean-ups without a password",
    ),
)


@dataclass(frozen=True)
class DropinResult:
    """What writing (or removing) one drop-in on this machine did."""

    name: str
    path: str
    written: bool
    reason: str = ""


def write_agent_dropins(
    user: str,
    *,
    directory: str | os.PathLike[str] = SUDOERS_DIR,
    run: Callable[..., Any] | None = None,
    manifest: str | os.PathLike[str] | None = None,
    sudo_version: str | None = None,
) -> list[DropinResult]:
    """Write the three drop-ins for ``user`` on **this** machine: the control
    node, whose agent is a child of the ``spark-pulse`` service and was never
    given one. The one function ``spark-pulse install`` calls, and the one the
    helper's install (#250) and the install roles (#289) call too.

    Each file's text is the shipped agent's (``spark-pulse-agent render sudoers``, the
    same rules a peer's install writes),
    written beside its destination under a name sudo ignores, **validated with
    ``visudo -cf`` before it is moved into place**, then ``chmod 0440`` and, as
    root, ``chown root:root``: a file that does not parse locks everyone out of
    sudo, so none that fails is ever left where sudo reads. Nothing here raises
    for an unwritable directory or a rejected file: the result says which
    drop-in failed and why, and the others are still written. ``run`` is
    ``subprocess.run`` and is replaced in tests.
    """
    runner = run or subprocess.run
    target = Path(directory)
    results: list[DropinResult] = []
    root = os.geteuid() == 0
    # Sudo reads this directory only when root owns what is in it; a file a
    # user wrote there would be ignored (or, worse, trusted by a looser sudo).
    if Path(directory) == Path(SUDOERS_DIR) and not root:
        reason = (
            "root owns /etc/sudoers.d: run `sudo spark-pulse install` so the "
            "drop-ins are written as root"
        )
        return [
            DropinResult(d.name, str(target / d.filename), False, reason)
            for d in SUDOERS_DROPINS
        ]
    for dropin in SUDOERS_DROPINS:
        final = target / dropin.filename
        stage = target / f".{dropin.filename}.new"
        try:
            content = dropin.text(user, sudo_version=sudo_version)
            stage.write_text(content)
            stage.chmod(0o440)
            check = runner(
                ["visudo", "-cf", str(stage)], capture_output=True, text=True
            )
            if check.returncode != 0:
                raise OSError(
                    f"visudo rejected it: {(check.stderr or check.stdout or '').strip()[:200]}"
                )
            if root:
                os.chown(stage, 0, 0)
            os.replace(stage, final)
            if root:
                landed = final.stat()
                if landed.st_uid != 0 or landed.st_mode & 0o7777 != 0o440:
                    final.unlink(missing_ok=True)
                    raise OSError("the file did not land owned by root with mode 0440")
        except Exception as exc:  # noqa: BLE001 - one drop-in never stops the others
            stage.unlink(missing_ok=True)
            results.append(DropinResult(dropin.name, str(final), False, str(exc)))
            continue
        results.append(DropinResult(dropin.name, str(final), True))
    # Remember what this install wrote, so uninstall removes those and nothing
    # an operator or another tool put under the same names.
    recorded = _read_manifest(_manifest_path(directory, manifest))
    names = sorted(set(recorded) | {r.name for r in results if r.written})
    if names != sorted(recorded):
        try:
            _write_manifest(_manifest_path(directory, manifest), names)
        except OSError as exc:
            results = [
                (
                    replace(
                        r,
                        reason=f"written, but not recorded ({exc}): "
                        "uninstall will leave it in place",
                    )
                    if r.written
                    else r
                )
                for r in results
            ]
    return results


#: Where the drop-ins an install wrote are recorded.
DROPIN_MANIFEST = "/etc/spark-pulse/agent-dropins.json"


def _manifest_path(
    directory: str | os.PathLike[str], manifest: str | os.PathLike[str] | None
) -> Path:
    if manifest is not None:
        return Path(manifest)
    if Path(directory) == Path(SUDOERS_DIR):
        return Path(DROPIN_MANIFEST)
    return Path(directory) / ".agent-dropins.json"


def _read_manifest(path: Path) -> list[str]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    known = {d.name for d in SUDOERS_DROPINS}
    return [n for n in data if isinstance(n, str) and n in known]


def _write_manifest(path: Path, names: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(names))


def remove_agent_dropins(
    *,
    directory: str | os.PathLike[str] = SUDOERS_DIR,
    manifest: str | os.PathLike[str] | None = None,
) -> list[DropinResult]:
    """Remove the drop-ins this install recorded writing, and only those: a
    file under the same name that nothing here recorded is left. A removal that
    fails is in the result (``written`` false, with the reason) for the caller
    to report."""
    path = _manifest_path(directory, manifest)
    recorded = set(_read_manifest(path))
    results: list[DropinResult] = []
    failed = False
    for dropin in SUDOERS_DROPINS:
        final = Path(directory) / dropin.filename
        if dropin.name not in recorded:
            if final.exists():
                results.append(
                    DropinResult(
                        dropin.name,
                        str(final),
                        False,
                        "not written by this install, so left in place",
                    )
                )
            continue
        try:
            final.unlink(missing_ok=True)
        except OSError as exc:
            failed = True
            results.append(DropinResult(dropin.name, str(final), False, str(exc)))
            continue
        results.append(DropinResult(dropin.name, str(final), True))
    if not failed:
        path.unlink(missing_ok=True)
    return results


#: The helper's three units and the subcommand each runs (#248; ``caches`` so the
#: three Linux capabilities the engine-cache repair needs are held by a unit
#: that hosts nothing else). Each has its own
#: runtime directory: systemd removes a unit's runtime directory when the unit
#: stops, so one shared directory would delete the other's socket on every
#: restart.
HELPER_UNITS = {
    "spark-pulse-helper.service": ("SERVE", "serve", "spark-pulse-helper"),
    "spark-pulse-actions.service": ("ACTIONS", "actions", "spark-pulse-actions"),
    "spark-pulse-caches.service": ("CACHES", "caches", "spark-pulse-caches"),
}

#: Where the installer (#250) puts the helper binary. Only ``ExecStart`` reads it.
HELPER_BINARY = "/usr/local/lib/spark-pulse/spark-pulse-helper"


class HelperUnitError(BootstrapError, ValueError):
    """A value that cannot be written into a helper unit, named in the message."""


def _unit_value(value: str, what: str) -> str:
    """``value`` safe to interpolate into a helper unit: one line, no whitespace
    (a second argument or path) and no ``%`` (a systemd specifier)."""
    if "\x00" in value or "%" in value or any(c.isspace() for c in value):
        raise HelperUnitError(
            f"{what} may not contain whitespace, a newline, a null byte or '%': {value!r}"
        )
    return value


def _helper_write_path(path: str, home: str) -> str:
    """A declared write path as the unit names it: ``~/`` is the agent user's home."""
    if path.startswith("~/"):
        return home.rstrip("/") + "/" + path[2:]
    if not path.startswith("/"):
        raise HelperUnitError(f"a helper write path must be absolute or ~/: {path!r}")
    return path


def render_helper_config(uid: int, *, allow_unsigned_updates: bool = True) -> str:
    """``/etc/spark-pulse/helper.toml``: the one uid the helper answers, and
    root's switch for updates without a signature.

    Rendered from the same ``uid`` :func:`render_helper_units` is given, so the
    units and the file the helper reads cannot name different agents.
    ``allow_unsigned_updates`` is ``true`` in every install until release
    signing lands (#356); a reinstall keeps an explicit ``false``
    (``agent/src/helper_install.rs``, which keeps it through an install).
    """
    if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
        raise HelperUnitError(f"{uid!r} is not a uid")
    switch = "true" if allow_unsigned_updates else "false"
    return f"agent_uid = {uid}\nallow_unsigned_updates = {switch}\n"


def render_helper_units(
    uid: int, group: str, home: str, *, binary: str = HELPER_BINARY
) -> dict[str, str]:
    """The helper's two services and their two sockets, keyed by unit name (#248).

    Each service is **socket-activated**: its ``.socket`` unit owns the path
    (``SocketMode=0660``, ``SocketUser=root``, ``SocketGroup=<group>``, the
    agent user's primary group) and hands the listening socket to the helper,
    which therefore never needs ``CAP_CHOWN`` to give the agent access. The
    socket unit removes the socket on stop; the service keeps its runtime
    directory across a restart (``RuntimeDirectoryPreserve=yes``) so a restart
    does not pull the socket out from under the socket unit.

    ``spark-pulse-helper.service`` runs ``serve`` (eBPF and read actions) and
    ``spark-pulse-actions.service`` runs ``actions`` (repairs and writes). Both
    are rendered from the actions' own declarations in ``helper.proto`` (see
    :mod:`spark_pulse.agent.helper_registry`): a unit's capability set is the
    union of what the actions it hosts declare, and the actions unit's
    ``ReadWritePaths=`` the union of their write paths, so granting something
    new is declaring it on the request message and nowhere else. An empty
    union renders an empty ``CapabilityBoundingSet=``, which systemd reads as
    *no capabilities*, not as the default of all.

    ``uid`` and ``group`` name the agent the helper serves (``group`` is its
    primary group; :func:`render_helper_config` writes the same ``uid`` into the
    file the helper reads); ``home`` is where a ``~/`` write path lands. Every
    interpolated value is checked for a newline, whitespace and ``%``.

    Both services carry ``ConditionPathExists=/etc/spark-pulse/helper.toml``
    and ``RestartPreventExitStatus=2`` (the helper's exit for a configuration it
    refuses, which a restart cannot fix). No ``StateDirectory=`` is granted
    until an action declares a state path.
    """
    from spark_pulse.agent import helper_registry

    render_helper_config(uid)  # validates the uid
    if not _POSIX_USERNAME.fullmatch(group):
        raise HelperUnitError(f"{group!r} is not a group a socket unit can name")
    _unit_value(home, "a home directory")
    _unit_value(binary, "a helper binary path")
    if not home.startswith("/"):
        raise HelperUnitError(f"a home directory must be absolute: {home!r}")

    units: dict[str, str] = {}
    for name, (unit, subcommand, runtime_dir) in HELPER_UNITS.items():
        hosted = helper_registry.hosted_by(unit)
        capabilities = sorted({c for a in hosted for c in a.capabilities})
        write_paths = sorted(
            {_helper_write_path(p, home) for a in hosted for p in a.write_paths}
        )
        for path in write_paths:
            _unit_value(path, "a write path")
        socket = "helper.sock" if unit == "SERVE" else f"{subcommand}.sock"
        lines = [
            "[Unit]",
            f"Description=spark-pulse privileged helper ({subcommand}) for uid {uid}",
            "Documentation=https://github.com/kharkevich-engineering-lab/spark-pulse",
            "After=local-fs.target",
            # Without the file the helper has no agent to answer; do not start.
            "ConditionPathExists=/etc/spark-pulse/helper.toml",
            "",
            "[Service]",
            "Type=simple",
            f"ExecStart={binary} {subcommand}",
            # Exit 2 is a configuration the helper refused; restarting cannot fix it.
            "RestartPreventExitStatus=2",
            "User=root",
            # Only for files the helper itself creates (it creates none today);
            # the socket's mode, owner and group are the .socket unit's.
            "UMask=0077",
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectKernelModules=yes",
            "ProtectControlGroups=yes",
            "RestrictAddressFamilies=AF_UNIX AF_NETLINK",
            # A capability set, or nothing at all: empty is `none`, not `all`.
            f"CapabilityBoundingSet={' '.join(capabilities)}".rstrip(),
            f"AmbientCapabilities={' '.join(capabilities)}".rstrip(),
            "ProtectSystem=strict",
            f"# {socket} lives in this unit's own runtime directory; see HELPER_UNITS.",
            f"RuntimeDirectory={runtime_dir}",
            "RuntimeDirectoryMode=0755",
            "RuntimeDirectoryPreserve=yes",
        ]
        if unit == "SERVE":
            lines += [
                "ProtectHome=yes",
                "SystemCallFilter=@system-service bpf perf_event_open",
                "Restart=on-failure",
            ]
        else:
            prefix = home.rstrip("/") + "/"
            home_paths = [p for p in write_paths if p.startswith(prefix)]
            other_paths = [p for p in write_paths if not p.startswith(prefix)]
            lines += [
                # Homes are not readable by the unit at all: a tmpfs stands in
                # for /home, and only the named paths under the agent's home
                # are bound back in, read-write. (`read-only` would show every
                # user's files to a unit that holds CAP_DAC_READ_SEARCH.)
                f"ProtectHome={'tmpfs' if home_paths else 'yes'}",
            ]
            # `-` so a knob this kernel lacks does not stop the unit; the
            # action reports itself unavailable instead.
            lines += [f"BindPaths=-{path}" for path in home_paths]
            lines += [f"ReadWritePaths=-{path}" for path in other_paths]
            # `actions` ends by exiting (#302), and must come back.
            lines += ["Restart=always"]
        lines += ["RestartSec=2", ""]
        units[name] = "\n".join(lines)
        socket_path = f"/run/{runtime_dir}/{socket}"
        units[name.removesuffix(".service") + ".socket"] = "\n".join(
            [
                "[Unit]",
                f"Description=spark-pulse privileged helper ({subcommand}) socket",
                "Documentation=https://github.com/kharkevich-engineering-lab/spark-pulse",
                "",
                "[Socket]",
                f"ListenStream={socket_path}",
                "SocketMode=0660",
                "SocketUser=root",
                f"SocketGroup={group}",
                "DirectoryMode=0755",
                "RemoveOnStop=yes",
                "",
                "[Install]",
                "WantedBy=sockets.target",
                "",
            ]
        )
    return units


#: Directives that are about running a unit, not about sandboxing it.
_NOT_SANDBOX = (
    "ExecStart=",
    "Restart=",
    "RestartSec=",
    "RestartPreventExitStatus=",
    "Type=",
)


def helper_unit_properties(
    unit_name: str, home: str, uid: int, group: str
) -> list[str]:
    """A unit's sandboxing as ``KEY=VALUE`` lines for ``systemd-run -p``.

    ``scripts/test-helper-sandbox.sh`` runs each registered action's
    ``dry-run`` under exactly these, so an action that needs more than its unit
    grants fails in CI instead of on a node.
    """
    text = render_helper_units(uid, group, home)[unit_name]
    in_service = False
    properties = []
    for line in text.splitlines():
        if line.startswith("["):
            in_service = line == "[Service]"
        elif in_service and line and not line.startswith("#"):
            if not line.startswith(_NOT_SANDBOX):
                properties.append(line)
    return properties


# ── The install ─────────────────────────────────────────────────────────────


@dataclass
class AgentInstallation:
    """A node's installed agent, as the installer left it."""

    paths: InstallPaths
    node_id: str
    bundle_name: str
    #: The bundle that was installed, so the helper installs from the same one.
    bundle: Any = None


def trust_host_key_for(
    host: str,
    host_key: HostKey,
    *,
    port: int = 22,
    report: InstallReport | None = None,
) -> bool:
    """Record a host key this control plane has *just verified*, for OpenSSH.

    The confirmation happens inside AsyncSSH — the browser shows the
    fingerprint, the operator confirms it, and the connection pins it — and
    that knowledge used to end there. OpenSSH is what rsync, scp and every
    later bulk transfer run under, and under ``StrictHostKeyChecking=yes`` it
    refused every bootstrapped node with *No ED25519 host key is known*. The
    workaround on a real cluster was ``ssh-keyscan``, which trusts whatever
    answers; this writes the key that was actually confirmed instead.

    Never called before the confirmation passes: a declined or mismatched key
    raises out of :func:`install_agent` long before this line is reached.

    Returns:
        Whether the control plane's known_hosts changed.
    """
    from spark_pulse.tools.ssh import trust_host_key

    try:
        changed = trust_host_key(host, host_key.openssh, port)
    except (OSError, ValueError) as exc:  # a read-only config dir, say
        logger.warning("could not record the host key for %s: %s", host, exc)
        if report is not None:
            report.note(f"could not record the host key for {host}: {exc}")
        return False
    if changed and report is not None:
        report.note(f"recorded the confirmed host key for {host}")
    return changed


async def install_agent(
    server: ControlPlaneServer,
    *,
    host: str,
    username: str,
    control_host: str,
    name: str = "",
    node_id: str = "",
    port: int = 22,
    connector: Connector | None = None,
    private_key: bytes | None = None,
    confirm_host_key: HostKeyConfirm | None = None,
    password_prompt: Prompt | None = None,
    sudo_password_prompt: Prompt | None = None,
    scope: str = "auto",
    bundle: AgentBundle | None = None,
    target: str = "",
    offer_sudoers: bool = False,
    install_helper: bool = False,
    force_helper: bool = False,
    connect_timeout: float = CONNECT_TIMEOUT,
) -> InstallReport:
    """Install, enrol and start an agent on ``host``. §3.1 end to end.

    ``scope`` is ``"auto"`` (prefer a rootless user unit), ``"user"`` or
    ``"system"``. An explicit scope is never quietly downgraded: if it cannot
    be had, the call fails naming the capability that is missing.

    ``node_id`` pins the identity to mint, for a caller that has already put
    the machine in the node registry. Omitted, enrolment mints a fresh one.
    """
    connector = connector or AsyncSSHConnector()
    report = InstallReport(host=host, username=username, name=name or host)

    host_key = await connector.host_key(host, port)
    report.host_key_fingerprint = host_key.fingerprint
    report.note(f"reached {host}:{port}, host key {host_key.fingerprint}")
    if confirm_host_key is not None and not await confirm_host_key(host_key):
        raise HostKeyDeclined(
            f"the host key for {host}:{port} ({host_key.fingerprint}) was not "
            "confirmed; nothing was sent"
        )

    password: str | None = None
    if private_key is not None:
        keypair = keypair_from_private_pem(private_key)
        report.note("using the SSH key supplied by the operator")
    else:
        keypair = await asyncio.to_thread(control_plane_keypair, server)
        report.key_generated = True
        if username == "root":
            # Detected before a password is even asked for. The node would
            # refuse it, and the refusal is indistinguishable from a wrong
            # password unless something says which it is.
            raise RootPasswordBootstrap(ROOT_PASSWORD_MESSAGE.format(host=host))
        if password_prompt is None:
            raise BootstrapError(
                f"no SSH key was supplied for {username}@{host} and there is no "
                "way to ask for a password"
            )
        password = await password_prompt(f"password for {username}@{host}")
        if password is None:
            raise BootstrapError(
                f"no SSH key and no password for {username}@{host}; nothing to do"
            )
        report.used_password = True
    report.public_key_fingerprint = keypair.fingerprint

    session = await connector.connect(
        host,
        username,
        port=port,
        password=password,
        private_key=None if password is not None else keypair.private_openssh,
        host_key=host_key,
    )
    try:
        if private_key is not None:
            # The operator's key opened the door; the control plane's own key
            # is what every later SSH to this node — an rsync of a model, a
            # reinstall, a removal — will present. Leave it behind now, while
            # the operator's key is in hand, or the first of those fails on a
            # node that was onboarded a month ago with a key nobody kept.
            await _install_public_key(
                session, await asyncio.to_thread(control_plane_keypair, server)
            )
            report.note("installed the control plane's public key")
        if password is not None:
            await _install_public_key(session, keypair)
            report.note("installed the control plane's public key")
            await session.close()
            # A *fresh* connection with the key and no password at all. §3.1
            # step 4: verify passwordless SSH works before going further, so a
            # failure here is a failure now rather than after the node has been
            # changed and the password is gone.
            session = await connector.connect(
                host,
                username,
                port=port,
                private_key=keypair.private_openssh,
                host_key=host_key,
            )
            report.note("verified passwordless SSH")

        installed = await _install_over(
            server,
            session,
            report=report,
            host=host,
            username=username,
            control_host=control_host,
            name=name or host,
            node_id=node_id,
            login_password=password,
            sudo_password_prompt=sudo_password_prompt,
            scope=scope,
            bundle=bundle,
            target=target,
            offer_sudoers=offer_sudoers,
            install_helper=install_helper,
            force_helper=force_helper,
            connect_timeout=connect_timeout,
        )
        await asyncio.to_thread(
            trust_host_key_for, host, host_key, port=port, report=installed
        )
        return installed
    finally:
        # The password's whole life is this function.
        password = None
        await session.close()


async def _install_over(
    server: ControlPlaneServer,
    session: NodeSession,
    *,
    report: InstallReport,
    host: str,
    username: str,
    control_host: str,
    name: str,
    node_id: str,
    login_password: str | None,
    sudo_password_prompt: Prompt | None,
    scope: str,
    bundle: AgentBundle | None,
    target: str,
    offer_sudoers: bool,
    connect_timeout: float,
    install_helper: bool = False,
    force_helper: bool = False,
) -> InstallReport:
    caps = await probe_node(session, username=username)
    report.capabilities = caps.to_dict()
    report.note(
        f"probed {caps.user}@{caps.hostname or host}: docker="
        f"{'yes' if caps.docker_socket else 'no'} linger={caps.linger} "
        f"user-manager={'yes' if caps.user_manager else 'no'} "
        f"sudo={caps.sudo.detail}"
    )
    if caps.is_mac:
        # The agent runs as the login user's launchd job, and what the drop-ins
        # allow is Linux's. Only the helper needs root there (#532).
        if offer_sudoers:
            report.note("a Mac needs no sudoers drop-ins")
        offer_sudoers = False

    chosen, reason = _choose_scope(caps, scope)
    if not caps.is_mac:
        await _refuse_beside_system_install(session, caps, host)
    paths = paths_for(chosen, caps)
    report.scope = chosen
    report.scope_reason = reason
    report.identity_dir = paths.identity_dir
    report.unit_path = paths.unit_path
    report.note(f"installing a {chosen} unit: {reason}")

    needs = _privileged_needs(caps, paths)
    # Writing the nmcli sudoers grant needs root even when nothing else does,
    # so a node that would otherwise need no elevation still has to offer a
    # password once when the caller asked for the grant.
    if offer_sudoers:
        needs = needs + [
            ("grant the agent passwordless nmcli for fabric config", "install -m 0440")
        ]
    # Only when there is a helper to install: a node that gets none must not be
    # asked for a password it would not use.
    if install_helper and _helper_build(bundle, target, caps) is not None:
        needs = needs + [
            (
                "install the privileged helper's root services",
                "spark-pulse-agent install-helper",
            )
        ]
    runner = PrivilegedRunner(session, caps, password=None, prompt=sudo_password_prompt)
    if needs and not all(runner.can(command) for _, command in needs):
        # Ask once, and only when something actually needs it. A node that
        # needs nothing elevated is never asked for a password at all.
        supplied = login_password
        if supplied is None and sudo_password_prompt is not None:
            supplied = await sudo_password_prompt(
                f"sudo password for {username}@{host} "
                f"(needed to: {'; '.join(why for why, _ in needs)})"
            )
        runner.offer_password(supplied)

    try:
        await _apply_capability_repairs(session, caps, runner, paths, report)
        installation = await _place_agent(
            server,
            session,
            runner,
            caps=caps,
            paths=paths,
            report=report,
            control_host=control_host,
            name=name,
            node_id=node_id,
            bundle=bundle,
            target=target,
            offer_sudoers=offer_sudoers,
        )
        report.node_id = installation.node_id
        if install_helper:
            await _install_helper(
                session,
                runner,
                caps,
                paths,
                report,
                installation.bundle,
                target,
                force_helper,
            )
        report.connected = await _wait_connected(
            server, installation.node_id, connect_timeout
        )
        if report.connected:
            report.note(f"{installation.node_id} is connected")
        else:
            status = (
                paths.status_command or f"{paths.systemctl} status {paths.unit_name}"
            )
            report.concede(
                "dial-home",
                f"the agent was installed and started but {installation.node_id} "
                "has not appeared in the hub",
                "check that the node can reach "
                f"{control_host}:{server.session_port}, and read "
                f"`{status}` on the node",
            )
        return report
    finally:
        runner.drop()
        report.privileged_calls = [asdict(call) for call in runner.calls] + (
            report.privileged_calls
        )


def _agent_target(
    bundle: AgentBundle | None, target: str, caps: NodeCapabilities
) -> str:
    return (
        (bundle.target if bundle is not None else "")
        or target
        or target_for_machine(caps.machine, caps.system)
    )


def _helper_build(
    bundle: AgentBundle | None, target: str, caps: NodeCapabilities
) -> Any:
    """The helper binary this control plane ships for the node, or ``None``."""
    return helper_binary(_agent_target(bundle, target, caps))


async def _install_helper(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    bundle: AgentBundle | None,
    target: str,
    force_helper: bool = False,
    agent_user: str = "",
) -> None:
    """Install the helper's root units after the agent (#250, #361), recording
    the outcome on ``report.helper``: the agent's own ``install-helper`` is
    uploaded with the bundle and run as root. Never raises: a node with no
    root, or an architecture with no helper build, is ``skipped`` with the
    reason. ``agent_user`` is the one account the helper will answer, the login
    user when it is empty."""
    cost = (
        "no GPU memory limit or sleep setting on this Mac"
        if caps.is_mac
        else "no eBPF telemetry or privileged repairs on this node"
    )
    force_hint = (
        "; pass force_helper in the install request (or run `spark-pulse "
        "install-helper --force` on the control node) to replace it regardless"
    )

    def skipped(reason: str, status: str = "skipped", extra: str = "") -> None:
        report.helper = {"status": status, "reason": reason}
        report.concede("helper", f"helper: {status}: {reason}", cost + extra)

    # Nothing in here may raise: the helper is a bonus on top of an agent that
    # is already installed.
    try:
        if _helper_build(bundle, target, caps) is None:
            skipped(
                "this control plane ships no helper build for "
                f"{caps.machine or 'this architecture'}"
            )
            return
        if bundle is None:
            bundle = await asyncio.to_thread(
                build_bundle, target=_agent_target(bundle, target, caps)
            )
        if bundle.helper_error:
            skipped(f"the agent bundle ships without the helper: {bundle.helper_error}")
            return
        outcome = await _run_helper_installer(
            session,
            runner,
            caps,
            paths,
            report,
            bundle,
            force_helper,
            agent_user or caps.user,
        )
    except Exception as exc:  # incl. a dead transport
        skipped(str(exc) or type(exc).__name__, "failed")
        return
    report.helper = outcome
    if outcome["status"] in ("skipped", "failed"):
        report.concede(
            "helper",
            f"helper: {outcome['status']}: {outcome['reason']}",
            cost + (force_hint if outcome.get("refused") == "downgrade" else ""),
        )
    else:
        report.note(f"helper: {outcome['status']} ({outcome['sha256'][:12]})")
        for notice in outcome.get("notices") or ():
            report.note(f"helper: {notice}")
        if outcome.get("note"):
            report.concede(
                "helper",
                f"helper: {outcome['note']}",
                "an older helper would not be refused over a newer one here",
            )


async def _run_helper_installer(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    bundle: AgentBundle,
    force: bool,
    agent_user: str,
) -> dict[str, Any]:
    """Upload the agent and the bundle it will read, run ``install-helper`` as
    root and read its report. The bundle is held to the digest computed here by
    the installer, after it has read the file once, so a file swapped on the
    node is refused rather than installed."""
    from spark_pulse.agent import helper_agent
    from spark_pulse.agent.bootstrap_probe import SudoDeclined

    binary = bundle_binary(bundle)
    installer = await _stage_installer(session, paths, binary, report)
    bundle_path = f"{paths.staging}/helper-bundle-{uuid.uuid4().hex[:12]}.tar.gz"
    root_dir = ""

    def skipped(status: str, reason: str) -> dict[str, Any]:
        return {
            "status": status,
            "reason": reason,
            "steps": [],
            "version": "",
            "sha256": "",
        }

    try:
        await session.upload(bundle.data, bundle_path, mode=0o600)
        # Root runs a copy it owns, after checking the copy's digest: the file
        # the login user uploaded stays theirs to replace until the moment it
        # is executed, so root never execs it.
        make = f"mktemp -d {paths.helper_root_dir}.XXXXXX"

        def commands_in(directory: str) -> tuple[str, str, str, str]:
            copy = f"{directory}/spark-pulse-agent"
            return (
                shlex.join(
                    ["install", "-m", "0755", "-o", "root", "-g", paths.root_group]
                    + [installer, copy]
                ),
                f"{paths.digest} {shlex.quote(copy)}",
                shlex.join(
                    helper_agent.install_argv(
                        copy,
                        agent_user=agent_user,
                        bundle=bundle_path,
                        bundle_sha256=hashlib.sha256(bundle.data).hexdigest(),
                        force=force,
                    )
                ),
                f"rm -rf {shlex.quote(directory)}",
            )

        # Every sudo step is checked before the first one runs: a partial
        # policy that allowed ``mktemp`` and nothing after it would leave a
        # root-owned directory behind. The directory's name is not known yet,
        # so the ones that name it, the removal included, are checked in the
        # shape ``mktemp`` makes, before anything is created.
        steps = (
            "make the directory",
            "copy the installer",
            "check the copy",
            "run the installer",
            "remove the directory",
        )
        for label, command in zip(
            steps, (make, *commands_in(f"{paths.helper_root_dir}.XXXXXX"))
        ):
            if not runner.can(command):
                return skipped(
                    "skipped",
                    f"no root to {label} for `install-helper`: "
                    + runner.why_not(command),
                )
        try:
            made = await runner.run(
                make, why="make a root-owned directory for the installer", timeout=60
            )
            root_dir = made.stdout.strip()
            if not made.ok or not root_dir.startswith("/"):
                return skipped("failed", "could not make a root-owned directory")
            put_command, sum_command, run_command, rm_command = commands_in(root_dir)
            # Again, now that the directory has its name (the removal included,
            # which was only checked against the placeholder); a refusal here
            # still reaches the ``finally`` that removes it.
            for label, command in zip(
                steps[1:], (put_command, sum_command, run_command, rm_command)
            ):
                if not runner.can(command):
                    return skipped(
                        "skipped",
                        f"sudo refused to {label} for `install-helper`: "
                        + runner.why_not(command)
                        + f"; the directory {root_dir} was made and may be "
                        f"left: sudo rm -rf {shlex.quote(root_dir)}",
                    )
            put = await runner.run(
                put_command,
                why="copy the installer where only root can change it",
                timeout=120,
            )
            if not put.ok:
                return skipped(
                    "failed",
                    f"could not copy the installer: {put.stderr.strip()[:200]}",
                )
            summed = await runner.run(
                sum_command,
                why="check the copy of the installer",
                timeout=120,
            )
            held = summed.stdout.split()[0] if summed.ok and summed.stdout else ""
            if held != hashlib.sha256(binary).hexdigest():
                return skipped(
                    "failed",
                    "the installer changed on the node between the upload and the "
                    "root copy; nothing was installed",
                )
            done = await runner.run(
                run_command,
                why="install the privileged helper's root services",
                timeout=HELPER_TIMEOUT,
            )
        except SudoDeclined as exc:
            return skipped("failed", f"root was declined ({exc.reason})")
        return helper_agent.outcome_of(
            helper_agent.parse_report(done.stdout),
            code=done.returncode,
            stderr=done.stderr,
        )
    finally:
        if root_dir.startswith(f"{paths.helper_root_dir}."):
            try:
                gone = await runner.run(
                    f"rm -rf {shlex.quote(root_dir)}",
                    why="remove the root copy of the installer",
                    timeout=60,
                )
                if not gone.ok:
                    raise BootstrapError(gone.stderr.strip() or "rm failed")
            except (
                Exception
            ) as exc:  # noqa: BLE001 - cleanup must not hide the real error
                logger.warning("could not remove %s", root_dir, exc_info=True)
                # `rm -rf` is not known until the directory has its name, so it
                # cannot be part of the up-front sudo check: a refusal here is
                # a leftover the operator is told about.
                report.concede(
                    "helper",
                    f"a root-owned directory was left on the node: {root_dir} "
                    f"({exc})",
                    f"remove it by hand: sudo rm -rf {shlex.quote(root_dir)}",
                )
        await _remove_staged(session, installer, bundle_path)


def _choose_scope(caps: NodeCapabilities, requested: str) -> tuple[str, str]:
    """The user unit, or a named refusal.

    The agent's installer writes the login user's own unit and nothing else:
    no root is needed to run it, and the helper answers exactly one agent uid,
    which a system unit running as root would hand to root. A node with no
    ``systemd --user`` manager (or a root login) is refused, with the reason,
    rather than given a second kind of install nothing else understands.
    """
    if requested not in ("auto", "user"):
        if requested == "system":
            raise BootstrapError(
                "a system unit was asked for, but the agent is installed only as "
                "the login user's own unit; nothing was installed"
            )
        raise BootstrapError(f"unknown install scope {requested!r}")
    if caps.is_root:
        raise BootstrapError(
            "the login user is root, which has no user manager to run the agent "
            "under; log in as the user the agent should run as. Nothing was "
            "installed"
        )
    if caps.is_mac:
        return "user", "a launchd job of the login user; no elevation is needed"
    if not caps.user_manager:
        raise BootstrapError(
            "no systemd --user manager is answering on this node, and the agent "
            "is installed only as a user unit; nothing was installed"
        )
    return "user", _user_scope_reason(caps)


def _user_scope_reason(caps: NodeCapabilities) -> str:
    if caps.linger:
        return (
            "a rootless user unit; lingering is already on, so no elevation is needed"
        )
    return "a rootless user unit; lingering is off and will be enabled if possible"


def _privileged_needs(
    caps: NodeCapabilities, paths: InstallPaths
) -> list[tuple[str, str]]:
    """Exactly what will need elevating, named, before anything is asked for."""
    needs: list[tuple[str, str]] = []
    if caps.is_mac:
        return needs
    if paths.scope == "user" and caps.linger is not True:
        needs.append(
            (f"enable lingering for {caps.user}", f"loginctl enable-linger {caps.user}")
        )
    if not caps.docker_socket:
        needs.append(
            (f"add {caps.user} to the docker group", f"usermod -aG docker {caps.user}")
        )
        # Adding the group is not enough on its own; a user-scope agent's
        # manager must be restarted to pick it up, and that is a second
        # elevated command the operator should see named before consenting.
        if paths.scope == "user" and caps.uid > 0:
            needs.append(
                (
                    f"apply the docker group to {caps.user}'s service manager",
                    f"systemctl restart user@{caps.uid}.service",
                )
            )
    return needs


async def _apply_capability_repairs(
    session: NodeSession,
    caps: NodeCapabilities,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    report: InstallReport,
) -> None:
    """Obtain what is missing where we can; record what we could not."""
    if caps.is_mac:
        return
    if paths.scope == "user" and caps.linger is not True:
        command = f"loginctl enable-linger {shlex.quote(caps.user)}"
        try:
            result = await runner.run(
                command, why=f"enable lingering for {caps.user}", timeout=30
            )
        except SudoDeclined as exc:
            report.concede(
                "linger",
                f"lingering is off for {caps.user} and could not be enabled: {exc.reason}",
                f"the agent will stop when {caps.user} logs out, and will not "
                "start at boot; it works while a session is open",
            )
        else:
            if result.ok:
                report.note(f"enabled lingering for {caps.user}")
            else:
                report.concede(
                    "linger",
                    f"loginctl enable-linger failed: {result.stderr.strip()[:200]}",
                    f"the agent will stop when {caps.user} logs out",
                )

    if not caps.docker_socket:
        detail = caps.docker_error or "docker version did not answer"
        command = f"usermod -aG docker {shlex.quote(caps.user)}"
        if runner.can(command):
            try:
                result = await runner.run(
                    command, why=f"add {caps.user} to the docker group", timeout=30
                )
            except SudoDeclined as exc:  # pragma: no cover - can() said yes
                result = None
                detail = f"{detail}; {exc.reason}"
            if result is not None and result.ok:
                report.note(f"added {caps.user} to the docker group")
                applied = await _apply_docker_group(
                    session, runner, caps, paths, report
                )
                if not applied:
                    report.concede(
                        "docker",
                        f"{caps.user} was not able to reach the Docker socket "
                        f"({detail}) and has been added to the docker group",
                        "the group takes effect on the next login, so the agent "
                        "cannot run containers until this user's systemd manager "
                        f"is restarted — `loginctl terminate-user {caps.user}` or "
                        "a reboot",
                    )
            else:
                report.concede(
                    "docker",
                    f"{caps.user} cannot reach the Docker socket: {detail}",
                    "the agent will enrol and stay connected, but every container "
                    "operation on this node will fail",
                )
        else:
            report.concede(
                "docker",
                f"{caps.user} cannot reach the Docker socket ({detail}) and "
                f"cannot be added to the docker group: {runner.why_not(command)}",
                "the agent will enrol and stay connected, but every container "
                "operation on this node will fail",
            )


async def _apply_docker_group(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
) -> bool:
    """Make the docker group the agent will start under take effect *now*.

    ``usermod -aG docker`` writes the group, but a process only picks up its
    groups when it is created, and the login user's ``systemd --user`` manager
    — the parent of a user-scope agent — was started before the group existed.
    So the agent would start without it and every container call would fail
    until the next login. Restarting ``user@<uid>.service`` (a system unit,
    hence root) rebuilds that manager with the new group, and the agent this
    install starts a moment later inherits it. A system-scope agent runs as
    root and reaches the socket regardless, so there is nothing to restart.

    Returns whether the group is now in effect for the agent to be started.
    """
    if paths.scope != "user":
        report.note(
            "the agent runs as root under a system unit; it reaches Docker directly"
        )
        return True
    if caps.uid <= 0:
        return False
    command = f"systemctl restart user@{caps.uid}.service"
    if not runner.can(command):
        return False
    try:
        result = await runner.run(
            command,
            why=f"apply the docker group to {caps.user}'s service manager",
            timeout=30,
        )
    except SudoDeclined:
        return False
    if result.ok:
        report.note(
            "restarted the user service manager, so the agent starts with the "
            "docker group and can run containers straight away"
        )
        return True
    return False


async def _refuse_beside_system_install(
    session: NodeSession, caps: NodeCapabilities, host: str
) -> None:
    """Never two agents on one node: a system unit an older control plane
    installed is refused, with the way out, before anything is written.

    The way out is removing the node, whose uninstaller stops and removes a
    system unit through sudo (the identity it held goes with it: a system
    install's identity is root's, not the login user's, so there is nothing to
    carry over)."""
    system = paths_for("system", caps)
    found = await session.run(
        f"test -e {shlex.quote(system.unit_path)} || "
        f"test -e {shlex.quote(system.install_root)}",
        timeout=20,
    )
    if found.ok:
        raise BootstrapError(
            f"{host} already runs the agent as a system unit "
            f"({system.unit_path}), which an older control plane installed; "
            "installing the user unit beside it would run two agents. Remove "
            "the node first (its uninstaller stops and removes the system unit "
            "through sudo), then install again. Nothing was installed"
        )


# ── Placing the agent ───────────────────────────────────────────────────────


async def _place_agent(
    server: ControlPlaneServer,
    session: NodeSession,
    runner: PrivilegedRunner,
    *,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    control_host: str,
    name: str,
    node_id: str,
    bundle: AgentBundle | None,
    target: str,
    offer_sudoers: bool,
) -> AgentInstallation:
    existing = await _read_identity(session, paths.identity_dir)
    converge_on: str = ""
    if existing is not None:
        converge_on = _converge_or_refuse(server, existing, paths, report)

    if bundle is None:
        target = target or target_for_machine(caps.machine, caps.system)
        if not target:
            raise MissingAgentBinary(
                f"{caps.hostname or 'this node'} is {caps.machine or 'of an unknown architecture'}"
                f", and spark-pulse ships an agent only for "
                f"{', '.join(sorted(ALL_TARGETS))}; nothing was installed"
            )
        bundle = build_bundle(target=target, cache_dir=server.directory / "bundles")
    report.bundle = {
        "version": bundle.version,
        "name": bundle.name,
        "size": bundle.size,
        "target": bundle.target,
        "binary_size": bundle.binary_size,
    }
    if bundle.helper_error:
        # The agent installs; the helper is left out of the bundle, and why.
        report.bundle["helper_error"] = bundle.helper_error
        report.note(f"the bundle ships without the helper: {bundle.helper_error}")

    installer = await _stage_installer(session, paths, bundle_binary(bundle), report)
    try:
        sudo_stdin, usable = (
            await _sudo_for_agent(runner, report) if offer_sudoers else (None, True)
        )
        # A password sudo refused is conceded once, here: the drop-ins are not
        # asked of the installer, which would only concede them a second time.
        offer = offer_sudoers and usable
        argv = [
            installer,
            "install",
            "--json",
            "--scope",
            "user",
            "--control",
            f"{control_host}:{server.session_port}",
            "--name",
            name,
        ]
        if offer:
            argv += ["--sudoers", ",".join(d.name for d in SUDOERS_DROPINS)]
        if sudo_stdin is not None:
            argv.append("--sudo-password-stdin")

        if converge_on:
            result = await session.run(
                shlex.join(argv), stdin=sudo_stdin, timeout=INSTALL_TIMEOUT
            )
        else:
            result = await _run_enrolling_install(
                server,
                session,
                paths=paths,
                argv=argv,
                sudo_stdin=sudo_stdin,
                control_host=control_host,
                name=name,
                node_id=node_id,
            )
        outcome = _agent_report(
            result, report, "the agent's installer", identity_dir=paths.identity_dir
        )
        report.note(f"the agent's installer ran on {report.host}")

        node_id = converge_on or str(outcome.get("node_id") or "")
        if not node_id:
            identity = await _read_identity(session, paths.identity_dir)
            node_id = str((identity or {}).get("node_id") or "")
        if not node_id:
            raise BootstrapError(
                "the agent's installer reported success but left no identity in "
                f"{paths.identity_dir}"
            )
        if not converge_on:
            report.note(f"enrolled as {node_id}")
    finally:
        await _remove_staged(session, installer)
    return AgentInstallation(
        paths=paths, node_id=node_id, bundle_name=bundle.name, bundle=bundle
    )


def _converge_or_refuse(
    server: ControlPlaneServer,
    existing: dict[str, Any],
    paths: InstallPaths,
    report: InstallReport,
) -> str:
    """Reuse an identity we know, or refuse by name. Never silently ignore it."""
    node_id = str(existing.get("node_id") or "")
    pin = str(existing.get("trust_bundle_pin") or "")
    known = server.ledger.get(node_id) if node_id else None
    if known is not None and (not pin or pin == server.trust_bundle_pin):
        report.converged = True
        report.note(
            f"this node is already enrolled as {node_id}; keeping that identity "
            "and reinstalling the agent around it"
        )
        return node_id
    if known is None:
        raise ExistingIdentity(
            f"{paths.identity_dir} already holds an identity ({node_id or 'unreadable'}) "
            "that this control plane has no record of — a node from another "
            "cluster, or one whose control-plane state was rebuilt. Honouring a "
            "token now would mint a second uuid and orphan the first. Either "
            "remove_node_and_identity() to wipe it and join fresh, or restore "
            "the control plane's enrollment ledger.",
            node_id=node_id,
            directory=paths.identity_dir,
        )
    raise ExistingIdentity(
        f"{paths.identity_dir} holds identity {node_id}, which is enrolled here "
        "but pinned to a different trust bundle — the CA was replaced while this "
        "node was away. Its certificate can no longer be renewed. Use "
        "reenroll_node() to wipe the identity and join again.",
        node_id=node_id,
        directory=paths.identity_dir,
    )


async def _stage_installer(
    session: NodeSession,
    paths: InstallPaths,
    binary: bytes,
    report: InstallReport,
) -> str:
    """Upload the agent binary to the login user's staging directory, hold it
    to the digest it was sent with, and check it runs. Returns its path.

    SSH's whole job here is this: carry one file to the node and start it. The
    binary is the new one by construction (the bundle being installed is always
    the shipped one), so a node whose own agent is too old to know ``install``
    is installed the same way as any other.
    """
    made = await session.run(
        f"mkdir -p -m 0700 {shlex.quote(paths.staging)}", timeout=30
    )
    if not made.ok:
        raise BootstrapError(
            f"could not create {paths.staging}: {made.stderr.strip()[:200]}"
        )
    # A name of its own per run, written under a temporary name and moved in:
    # an earlier run's copy may still be executing, and nothing here ever
    # writes into a file somebody is running.
    unique = uuid.uuid4().hex[:12]
    staged = f"{paths.staging}/spark-pulse-agent-{unique}"
    part = f"{staged}.part"
    try:
        await session.upload(binary, part, mode=0o700)
        expected = hashlib.sha256(binary).hexdigest()
        digest = await session.run(f"{paths.digest} {shlex.quote(part)}", timeout=60)
        fields = digest.stdout.split()
        if not digest.ok or not fields or fields[0] != expected:
            raise BootstrapError(
                "the agent binary on the node does not match the one that was "
                f"sent (expected {expected[:12]}, the node says "
                f"{fields[0][:12] if fields else 'nothing'}); nothing was run"
            )
        moved = await session.run(
            f"mv -f {shlex.quote(part)} {shlex.quote(staged)}", timeout=30
        )
        if not moved.ok:
            raise BootstrapError(
                f"could not put the agent binary in place: {moved.stderr.strip()[:200]}"
            )
        verify = await session.run(
            f"{shlex.quote(staged)} {VERIFY_COMMAND}", timeout=120
        )
        if not verify.ok:
            raise BootstrapError(
                "the agent binary does not run on this node — most often one "
                "built for a different architecture. Nothing has been installed. "
                f"The node said: {(verify.stderr or verify.stdout).strip()[:400]}"
            )
    except BaseException:
        await _remove_staged(session, staged, part)
        raise
    report.note(
        f"uploaded the agent ({len(binary)} bytes, sha256 {expected[:12]}) "
        "and it runs on the node"
    )
    return staged


async def _remove_staged(session: NodeSession, *files: str) -> None:
    """Take the uploaded installer off the node. Never raises: it runs on the
    way out of a failure."""
    try:
        await session.run(
            "rm -f " + " ".join(shlex.quote(f) for f in files), timeout=30
        )
    except Exception:  # noqa: BLE001 - cleanup must not hide the real error
        logger.warning("could not remove the staged installer", exc_info=True)


async def _sudo_for_agent(
    runner: PrivilegedRunner, report: InstallReport
) -> tuple[str | None, bool]:
    """The sudo password, as the line the agent's installer reads, once it has
    been tried: a refused one is asked for again here (sudo need not use the
    login password), and a node that cannot be elevated is told so before the
    installer is started rather than after."""
    if not runner.has_password:
        return None, True
    try:
        await runner.run("true", why="check the sudo password", timeout=30)
    except (SudoDeclined, BootstrapError) as exc:
        report.concede(
            "sudoers",
            f"the sudo password was not accepted: {exc}",
            "the agent's sudoers drop-ins are skipped; fabric, memory and the "
            "doctor's clean-ups will ask for a password until they are installed",
        )
        return None, False
    return runner.stdin_for_agent(), True


async def install_sudoers_dropins(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    *,
    bundle: AgentBundle | None = None,
    kinds: Iterable[str] | None = None,
) -> None:
    """Write the node's sudoers drop-ins again, through the agent: all three, or
    the ``kinds`` named (the doctor leaves out one this machine's sudo cannot
    take).

    The doctor's repair for a drop-in that is missing or has drifted: the
    shipped binary is uploaded and run as ``install --sudoers-only``, which
    stages, checks with ``visudo -cf`` and moves each into place — the same
    code the install runs, with no release laid out, no unit written and no
    enrolment. Raises :class:`BootstrapError` when it could not.
    """
    named = ",".join(kinds if kinds is not None else (d.name for d in SUDOERS_DROPINS))
    asked = ["--sudoers-only", "--sudoers", named]
    await _run_shipped_installer(session, runner, caps, paths, report, asked, bundle)


async def start_at_boot(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
) -> None:
    """Make a Mac's agent start with nobody logged in (``install --boot-only``)."""
    await _run_shipped_installer(
        session, runner, caps, paths, report, ["--boot-only"], None
    )


async def _run_shipped_installer(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    asked: list[str],
    bundle: AgentBundle | None,
) -> None:
    """Upload the shipped agent and run one part of its ``install``: the agent
    on the node may be too old to know the flag."""
    if bundle is None:
        target = target_for_machine(caps.machine, caps.system)
        if not target:
            raise MissingAgentBinary(
                f"{caps.machine or 'an unknown architecture'} has no shipped agent "
                "to run the installer with"
            )
        binary = agent_binary(target).read_bytes()
    else:
        binary = bundle_binary(bundle)
    installer = await _stage_installer(session, paths, binary, report)
    try:
        sudo_stdin, _usable = await _sudo_for_agent(runner, report)
        argv = [installer, "install", "--json", *asked]
        if sudo_stdin is not None:
            argv.append("--sudo-password-stdin")
        result = await session.run(
            shlex.join(argv), stdin=sudo_stdin, timeout=INSTALL_TIMEOUT
        )
        _agent_report(result, report, "the agent's installer")
    finally:
        await _remove_staged(session, installer)


async def _run_enrolling_install(
    server: ControlPlaneServer,
    session: NodeSession,
    *,
    paths: InstallPaths,
    argv: list[str],
    sudo_stdin: str | None,
    control_host: str,
    name: str,
    node_id: str,
) -> RunResult:
    """Mint, deliver, run the installer (which enrols after every privileged
    step and before the unit starts), shred, invalidate. §3.1 steps 5, 7, 8."""
    token = server.mint_token(name, node_id=node_id)
    token_file = f"{paths.staging}/token"
    command = shlex.join(
        [
            *argv,
            "--enroll-target",
            f"{control_host}:{server.enrollment_port}",
            "--pin",
            server.trust_bundle_pin,
            "--token-file",
            token_file,
        ]
    )
    closed = False
    entered = False

    async def close() -> None:
        """End the token and the window, once. The revoke comes first: a node
        that cannot run the shred must not leave the token live."""
        nonlocal closed
        if closed:
            return
        closed = True
        server.revoke_token(token)
        if entered:
            await server.window_exit()

    running: asyncio.Future[RunResult] | None = None
    spent_at: float | None = None
    try:
        # Inside the try: whatever fails from here on, the token minted above
        # is revoked on the way out.
        await server.window_enter()
        entered = True
        # A file, not an argument. `ps` on the node would show an argv.
        await session.upload(f"{token}\n".encode(), token_file, mode=0o600)
        running = asyncio.ensure_future(
            session.run(command, stdin=sudo_stdin, timeout=INSTALL_TIMEOUT)
        )
        while True:
            finished, _ = await asyncio.wait({running}, timeout=0.2)
            if finished:
                break
            # The installer enrols after every privileged step and before it
            # starts the unit: once the token is spent, the listener has done
            # its job, and stays open for nothing while the unit starts.
            grant = server.ledger.token_for(token)
            if spent_at is None and (grant is None or grant.used_at):
                spent_at = time.monotonic()
            # The certificate is still on its way to the node when the token is
            # first seen spent: the window stays up as long as a join's does
            # after its token (``release_soon``), then closes.
            if (
                spent_at is not None
                and time.monotonic() - spent_at >= ENROL_ANSWER_GRACE
            ):
                await close()
        result = running.result()
    finally:
        if running is not None and not running.done():
            running.cancel()
        # Whatever happened, the token stops being usable and stops existing on
        # the node. §3.1 step 8, and it runs on the failure path too.
        await close()
        await session.run(
            f"shred -u {shlex.quote(token_file)} 2>/dev/null || "
            f"rm -f {shlex.quote(token_file)}",
            timeout=30,
        )
    return result


def _agent_report(
    result: RunResult,
    report: InstallReport,
    what: str,
    *,
    identity_dir: str = "",
    warnings: bool = True,
) -> dict[str, Any]:
    """The JSON the agent printed, or the reason there is none.

    Exit status 2 is the installer's own refusal to replace an identity it
    holds (another control plane's, or one it could not ask about): it raises
    :class:`ExistingIdentity`, with the directory, so the router's specific
    answer still applies. The agent's steps, sudo calls and (unless
    ``warnings`` is false) warnings are recorded before any of that."""
    try:
        outcome = json.loads(result.stdout)
        if not isinstance(outcome, dict):
            raise ValueError("not an object")
    except ValueError:
        raise BootstrapError(
            f"{what} on {report.host} printed no report: "
            f"{(result.stderr or result.stdout).strip()[:400] or 'no output'}"
        ) from None
    # What the agent did is recorded whether or not it finished: a run that
    # failed on its fourth step still took three, and the report says which.
    _record_agent_steps(report, outcome)
    if warnings:
        _record_agent_warnings(report, outcome)
    if not outcome.get("ok"):
        reason = str(outcome.get("error") or result.stderr).strip()[:400]
        if result.returncode == 2:
            raise ExistingIdentity(
                f"the agent on {report.host} refused to enrol: {reason}",
                directory=identity_dir,
            )
        raise BootstrapError(f"{what} failed on {report.host}: {reason}")
    return outcome


def _record_agent_steps(report: InstallReport, outcome: dict[str, Any]) -> None:
    """The agent's own account of what it did, in the report's shape.

    Each step it took that left something behind becomes a note; each ``sudo``
    it ran is in the privileged calls beside the ones this side made, with the
    exit status it had."""
    for step in outcome.get("steps") or []:
        action, target = str(step.get("action", "")), str(step.get("target", ""))
        status = step.get("status")
        failed = isinstance(status, int) and status != 0
        if action in ("write", "symlink", "extract", "enrol"):
            report.note(f"{action} {target}")
        if (
            action == "run"
            and not failed
            and " mv -T " in target
            and "/etc/sudoers.d/" in target
        ):
            report.note(f"installed {target.rsplit(' ', 1)[-1]}")
        if action == "run" and target.startswith("sudo "):
            report.privileged_calls.append(
                {
                    "why": "run by the agent's installer",
                    "command": target,
                    "via": "agent sudo",
                    "returncode": status if isinstance(status, int) else 0,
                }
            )


def _record_agent_warnings(report: InstallReport, outcome: dict[str, Any]) -> None:
    """Each warning is a concession, filed under the capability the agent named,
    because it is something the operator gave up."""
    lost = {d.name: d.lost for d in SUDOERS_DROPINS}
    for warning in outcome.get("warnings") or []:
        cost = lost.get(str(warning.get("dropin") or ""))
        report.concede(
            str(warning.get("capability") or "install"),
            str(warning.get("message") or ""),
            cost or "the agent's installer carried on without it",
        )


# ── Uninstall, remove, re-enrol ─────────────────────────────────────────────


async def uninstall_agent_keep_identity(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None = None,
    sudo_password_prompt: Prompt | None = None,
    bundle: AgentBundle | None = None,
) -> InstallReport:
    """Stop and remove the agent, **keeping** the node's identity.

    The node stays a member of the cluster. Installing again rejoins as the
    same uuid with the same certificate, because :class:`InstallPaths` puts the
    identity directory outside the install root and this function does not
    touch it. k3s's uninstall does the same and that asymmetry is why reinstall
    works there; the difference here is that it has a name and a sibling.

    The sibling is :func:`remove_node_and_identity`, which does not keep it.
    """
    return await _tear_down(
        server,
        access,
        connector=connector,
        sudo_password_prompt=sudo_password_prompt,
        destroy_identity=False,
        bundle=bundle,
    )


async def remove_node_and_identity(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None = None,
    sudo_password_prompt: Prompt | None = None,
    bundle: AgentBundle | None = None,
) -> InstallReport:
    """Stop and remove the agent **and wipe its identity**. Re-enrolment required.

    This is §3.1's *Remove*, and it is destructive: the node's uuid, key and
    certificate are gone, the control plane forgets it, and installing again
    produces a *different* node. Use :func:`uninstall_agent_keep_identity` when
    the node is coming back.
    """
    return await _tear_down(
        server,
        access,
        connector=connector,
        sudo_password_prompt=sudo_password_prompt,
        destroy_identity=True,
        bundle=bundle,
    )


async def _tear_down(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None,
    sudo_password_prompt: Prompt | None,
    destroy_identity: bool,
    bundle: AgentBundle | None = None,
) -> InstallReport:
    report = InstallReport(host=access.host, username=access.username)
    held: dict[str, str] = {}
    try:
        return await _tear_down_agent(
            server,
            access,
            report=report,
            held=held,
            connector=connector,
            sudo_password_prompt=sudo_password_prompt,
            destroy_identity=destroy_identity,
            bundle=bundle,
        )
    except (BootstrapError, MissingAgentBinary, OSError) as exc:
        # A *remove* whose teardown was refused still has to end with the
        # control plane forgetting the node, when it knows which one: leaving
        # the ledger entry behind is how a removed node keeps being listed.
        node_id = held.get("node_id", "")
        if not (destroy_identity and node_id):
            raise
        server.ledger.remove(node_id)
        report.node_id = node_id
        report.concede(
            "install",
            f"the agent on {access.host} could not be removed: {exc}",
            "the node's ledger entry was removed anyway; stop and remove its "
            "agent on the node by hand",
        )
        report.note(f"forgot {node_id} without removing the agent")
        return report


async def _tear_down_agent(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    report: InstallReport,
    held: dict[str, str],
    connector: Connector | None,
    sudo_password_prompt: Prompt | None,
    destroy_identity: bool,
    bundle: AgentBundle | None = None,
) -> InstallReport:
    session = await open_node_session(server, access, connector=connector)
    installer = ""
    try:
        caps = await probe_node(session, username=access.username)
        report.capabilities = caps.to_dict()
        user_paths = paths_for("user", caps)
        if destroy_identity:
            known = await _read_identity(session, user_paths.identity_dir)
            if known and known.get("node_id"):
                held["node_id"] = str(known["node_id"])
        detected = await detect_installation(session, caps)
        paths = detected or user_paths
        if detected is None:
            # Nothing to stop. A wipe is still owed when an identity is left.
            left = await session.run(
                f"test -e {shlex.quote(user_paths.identity_dir)}", timeout=20
            )
            if not (destroy_identity and left.ok):
                report.note("no spark-pulse agent unit found on this node")
                return report
        report.scope = paths.scope
        report.identity_dir = paths.identity_dir
        report.unit_path = paths.unit_path
        if paths.scope != "user":
            report.note(
                f"{paths.unit_path} is a system unit an older control plane "
                "installed; the agent's uninstaller removes it through sudo"
            )

        if bundle is None:
            target = target_for_machine(caps.machine, caps.system)
            if not target:
                raise MissingAgentBinary(
                    f"{caps.hostname or 'this node'} is "
                    f"{caps.machine or 'of an unknown architecture'}; there is no "
                    "agent to run the uninstaller with"
                )
            binary = agent_binary(target).read_bytes()
        else:
            binary = bundle_binary(bundle)
        installer = await _stage_installer(session, user_paths, binary, report)

        argv = [installer, "uninstall", "--json"]
        if destroy_identity:
            argv.append("--remove-identity")
        first = await session.run(shlex.join(argv), timeout=UNINSTALL_TIMEOUT)
        outcome = _agent_report(
            first, report, "the agent's uninstaller", warnings=False
        )

        # Whatever needs root is the agent's to remove, through sudo. It says
        # when sudo wanted a password for something it knows is there (a
        # drop-in it recorded, a system unit); a password is asked for only
        # then, and never failing the rest: an empty one or a refused one
        # leaves them and says so. Drop-ins nobody recorded are not asked for.
        final = outcome
        if outcome.get("sudo_pending") and sudo_password_prompt is not None:
            runner = PrivilegedRunner(session, caps)
            try:
                typed = await sudo_password_prompt(
                    f"sudo password for {access.username} "
                    "(to remove the agent's root-owned files)"
                )
                runner.offer_password(typed or None)
                sudo_stdin, _usable = await _sudo_for_agent(runner, report)
                if sudo_stdin is not None:
                    second = await session.run(
                        shlex.join(
                            [*argv, "--privileged-only", "--sudo-password-stdin"]
                        ),
                        stdin=sudo_stdin,
                        timeout=UNINSTALL_TIMEOUT,
                    )
                    done = _agent_report(second, report, "the agent's uninstaller")
                    final = {
                        **done,
                        "node_id": done.get("node_id") or outcome.get("node_id"),
                        "removed_identity": bool(
                            outcome.get("removed_identity")
                            or done.get("removed_identity")
                        ),
                    }
            except BootstrapError as exc:
                report.concede(
                    "sudoers",
                    f"the root-owned part of the removal did not finish: {exc}",
                    "the sudoers drop-ins stay until they are removed by hand",
                )
            finally:
                runner.drop()
        if final is outcome:
            _record_agent_warnings(report, outcome)
        node_id = str(
            final.get("node_id") or outcome.get("node_id") or held.get("node_id") or ""
        )
        report.node_id = node_id
        if outcome.get("found"):
            removed = _removals(outcome) | _removals(final)
            gone = [t for t in (paths.unit_path, paths.install_root) if t in removed]
            if gone:
                report.note("removed " + " and ".join(gone))
            if paths.unit_path not in removed:
                report.concede(
                    "install",
                    f"{paths.unit_path} was left in place: the agent's "
                    "uninstaller did not report removing it",
                    "stop and remove the unit by hand, or remove the node again "
                    "with the sudo password",
                )
        await session.run(f"rm -rf {shlex.quote(user_paths.staging)}", timeout=30)
        installer = ""

        # The ledger is touched, and the identity called gone, only when the
        # agent says it removed one.
        if destroy_identity:
            if final.get("removed_identity"):
                if node_id:
                    server.ledger.remove(node_id)
                report.note(
                    f"wiped {paths.identity_dir}"
                    + (f" and forgot {node_id}" if node_id else "")
                    + "; this node must be enrolled again to rejoin"
                )
            elif outcome.get("sudo_pending") and final is outcome:
                report.note(
                    "no identity was removed: sudo was not available, so a "
                    "root-owned identity left by an older install stays"
                    + (f" at {paths.identity_dir}" if paths.identity_dir else "")
                )
            else:
                report.note(
                    "no identity was removed: the agent found none to wipe"
                    + (f" at {paths.identity_dir}" if paths.identity_dir else "")
                )
        else:
            report.note(
                f"kept {paths.identity_dir}; installing again rejoins as "
                f"{node_id or 'the same node'}"
            )
        return report
    finally:
        if installer:
            await _remove_staged(session, installer)
        await session.close()


def _removals(outcome: dict[str, Any]) -> set[str]:
    """What the agent's steps show it removed: its own ``remove`` steps and the
    ``rm -rf`` it ran through sudo that exited cleanly."""
    removed: set[str] = set()
    for step in outcome.get("steps") or []:
        action, target = str(step.get("action", "")), str(step.get("target", ""))
        status = step.get("status")
        if action == "remove":
            removed.add(target)
        elif (
            action == "run"
            and " rm -rf " in f" {target} "
            and (status is None or status == 0)
        ):
            removed.add(target.rsplit(" ", 1)[-1])
    return removed


async def reenroll_node(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    control_host: str,
    name: str = "",
    connector: Connector | None = None,
    **install_kwargs: Any,
) -> InstallReport:
    """*Remove*, then join: a new uuid for a node that must start over.

    Deliberately not something any other function does implicitly. Everything
    the node was — its uuid, its certificate, its place in the ledger — is
    destroyed, and the cluster sees a new machine afterwards. Call this only
    when that is the intention.
    """
    await remove_node_and_identity(server, access, connector=connector)
    private_key = access.private_key
    if not private_key:
        keypair = await asyncio.to_thread(control_plane_keypair, server)
        private_key = keypair.private_openssh
    return await install_agent(
        server,
        host=access.host,
        username=access.username,
        control_host=control_host,
        name=name or access.host,
        port=access.port,
        connector=connector,
        private_key=private_key,
        **install_kwargs,
    )


# ── Small remote helpers ────────────────────────────────────────────────────


async def _install_public_key(session: NodeSession, keypair: KeyPair) -> None:
    """Append the public half to ``authorized_keys``, idempotently.

    Four plain commands rather than one clever one. The key travels as an
    uploaded file, not as an argument — an argument is visible in ``ps`` to
    every user on the node — and the ``grep -qxF -f`` makes a second install a
    no-op rather than a growing file.
    """
    home = (await session.run("printf '%s\\n' \"$HOME\"", timeout=20)).stdout.strip()
    if not home:
        raise BootstrapError("the node did not report a home directory")
    staged = f"{home}/.ssh/spark-pulse-control-plane.pub"
    authorized = f"{home}/.ssh/authorized_keys"

    made = await session.run(f"mkdir -p -m 0700 {shlex.quote(home)}/.ssh", timeout=20)
    if not made.ok:
        raise BootstrapError(
            f"could not create {home}/.ssh: {made.stderr.strip()[:200]}"
        )
    await session.upload(f"{keypair.public_openssh}\n".encode(), staged, mode=0o644)
    await session.run(
        f"touch {shlex.quote(authorized)} && chmod 600 {shlex.quote(authorized)}",
        timeout=20,
    )
    result = await session.run(
        f"grep -qxF -f {shlex.quote(staged)} {shlex.quote(authorized)} || "
        f"cat {shlex.quote(staged)} >> {shlex.quote(authorized)}",
        timeout=20,
    )
    if not result.ok:
        raise BootstrapError(
            f"could not install the public key: {result.stderr.strip()[:200]}"
        )


async def _read_identity(
    session: NodeSession, identity_dir: str
) -> dict[str, Any] | None:
    """The node's ``identity.json``, or ``None`` if it has never enrolled."""
    result = await session.run(
        f"cat {shlex.quote(identity_dir)}/identity.json 2>/dev/null", timeout=30
    )
    if not result.ok or not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise BootstrapError(
            f"{identity_dir}/identity.json is present but unreadable; this node "
            "holds half an identity and needs a human before anything is "
            "installed over it"
        )


async def detect_installation(
    session: NodeSession, caps: NodeCapabilities
) -> InstallPaths | None:
    """Which scope this node was installed with, by looking rather than asking."""
    for scope in ("user",) if caps.is_mac else ("user", "system"):
        paths = paths_for(scope, caps)
        found = await session.run(
            f"test -e {shlex.quote(paths.unit_path)} || "
            f"test -e {shlex.quote(paths.install_root)}",
            timeout=20,
        )
        if found.ok:
            return paths
    return None


async def _wait_connected(
    server: ControlPlaneServer, node_id: str, timeout: float
) -> bool:
    """Whether the agent dialled home and the hub sees it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.hub.is_connected(node_id):
            return True
        await asyncio.sleep(0.1)
    return server.hub.is_connected(node_id)
