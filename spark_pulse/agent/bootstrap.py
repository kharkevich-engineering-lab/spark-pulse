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
5. **Probe, then choose the least-privilege install that works.** The default
   on this hardware turns out to need no root whatsoever: the login user is in
   ``docker`` and lingering is on, so a ``systemctl --user`` unit is a complete
   installation with zero ``sudo`` calls. Root is the unusual case, not the
   assumed one — and none of this is assumed, it is measured
   (:mod:`spark_pulse.agent.bootstrap_probe`).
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
import json
import logging
import os
import re
import shlex
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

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
    Prompt,
    ROOT_PASSWORD_MESSAGE,
    RootPasswordBootstrap,
    generate_keypair,
    keypair_from_private_pem,
)
from spark_pulse.agent.bundle import (
    TARGETS,
    VERIFY_COMMAND,
    AgentBundle,
    MissingAgentBinary,
    build_bundle,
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
    "reenroll_node",
    "remove_node_and_identity",
    "render_helper_config",
    "render_helper_units",
    "render_sudoers",
    "SUDOERS_DROPINS",
    "write_agent_dropins",
    "remove_agent_dropins",
    "render_unit",
    "render_unit_template",
    "render_helper_templates",
    "render_sudoers_templates",
    "SUDOERS_SENTINEL_USER",
    "substitute_unit_template",
    "trust_host_key_for",
    "uninstall_agent_keep_identity",
]

#: The unit's name in both scopes. One name, so an operator debugging a node
#: types the same thing whichever way it was installed.
UNIT_NAME = "spark-pulse-agent.service"

#: How long to wait for the agent to appear in the hub after being started.
CONNECT_TIMEOUT = 90.0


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

    @property
    def unit_path(self) -> str:
        return f"{self.unit_dir}/{self.unit_name}"

    @property
    def launcher(self) -> str:
        return f"{self.install_root}/current/bin/spark-pulse-agent"

    @property
    def wanted_by(self) -> str:
        return "default.target" if self.scope == "user" else "multi-user.target"


def paths_for(scope: str, caps: NodeCapabilities) -> InstallPaths:
    """The layout for ``scope`` on a node described by ``caps``."""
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
    key = access.private_key or control_plane_keypair(server).private_openssh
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


def _single_line(value: str, what: str) -> str:
    """``value`` with no way to become a second directive.

    A systemd unit and a sudoers file are both line-oriented, so a newline in
    an interpolated value is not a formatting problem — it is a new directive,
    or a new sudo rule, written by whoever supplied the value. Node names and
    remote usernames both reach these renderers, so both are checked here
    rather than trusted because of where they came from.
    """
    if any(character in value for character in "\r\n\x00"):
        raise BootstrapError(
            f"{what} may not contain a newline or a null byte: {value!r}"
        )
    return value


def render_unit(
    paths: InstallPaths, control_target: str, *, node_name: str = ""
) -> str:
    """The systemd unit. ``Restart=`` is a backstop, not the mechanism.

    The agent already redials with backoff, so a control plane
    that restarts does not need systemd's help and a flapping unit would only
    hide that. ``Restart=on-failure`` is here for a process that actually died.

    ``RestartPreventExitStatus=2`` is the important line. Exit 2 from the agent
    means "already enrolled and handed a token" or "missing inputs" — a
    configuration error a restart cannot fix. Without this, systemd would loop
    on it forever and the operator would see a unit that is "activating"
    instead of a unit that has told them what is wrong.
    """
    description = "spark-pulse node agent"
    if node_name:
        description += f" ({_single_line(node_name, 'a node name')})"
    _single_line(control_target, "a control target")
    _single_line(paths.identity_dir, "an identity directory")
    _single_line(paths.launcher, "a launcher path")
    return f"""[Unit]
Description={description}
Documentation=https://github.com/kharkevich-engineering-lab/spark-pulse
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=SPARK_PULSE_AGENT_DIR={paths.identity_dir}
ExecStart={paths.launcher} --control {control_target}
# A backstop, not the reconnection mechanism: the agent redials on its own.
Restart=on-failure
RestartSec=5
# Exit 2 is a configuration error the agent has already explained. Looping on
# it would replace that explanation with a unit stuck in 'activating'.
RestartPreventExitStatus=2
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy={paths.wanted_by}
"""


#: The placeholders in the unit template a join bundle carries (#311). Each is
#: replaced by the installer script with a fixed ``sed``; none is ever a value
#: the node did not measure or the operator's command did not carry.
UNIT_PLACEHOLDERS = ("@AGENT_USER@", "@AGENT_UID@", "@AGENT_HOME@", "@CONTROL@")


#: Stand-ins for the agent's uid, primary group and home in the helper
#: templates a join bundle carries (#311); the script replaces them with
#: ``sed`` and a test holds the result equal to ``render_helper_units``.
HELPER_SENTINEL_UID = 4294967294
HELPER_SENTINEL_GROUP = "SPARKPULSE_AGENT_GROUP"
HELPER_SENTINEL_HOME = "/SPARKPULSE_AGENT_HOME"


def render_helper_templates() -> dict[str, str]:
    """``helper.toml`` and the helper's four units, for the sentinel agent.

    From :func:`render_helper_units` and :func:`render_helper_config`, so the
    join script installs what the SSH installer installs.
    """
    return {
        "helper.toml": render_helper_config(HELPER_SENTINEL_UID),
        **render_helper_units(
            HELPER_SENTINEL_UID, HELPER_SENTINEL_GROUP, HELPER_SENTINEL_HOME
        ),
    }


def render_unit_template() -> str:
    """The user-scope unit with ``@...@`` placeholders for the join script.

    Rendered by :func:`render_unit` itself, so the unit a script writes and the
    unit the SSH installer writes for the same user are one text (a test holds
    them equal). ``@AGENT_USER@`` and ``@AGENT_UID@`` are substituted wherever
    they occur; the user-scope layout names the home directory only.
    """
    caps = NodeCapabilities(user="@AGENT_USER@", uid=0, home="@AGENT_HOME@")
    return render_unit(paths_for("user", caps), "@CONTROL@")


#: A valid user name the sudoers renderers accept, standing for the agent
#: user in the drop-in templates a join bundle carries. The script replaces it
#: with ``sed``; a test holds the result equal to the renderer's own output.
SUDOERS_SENTINEL_USER = "SPARKPULSE_AGENT_USER"


def render_sudoers_templates() -> dict[str, str]:
    """The three sudoers drop-ins ``--sudoers`` installs, for the sentinel user.

    From the same renderers the SSH installer uses, so the two paths cannot
    drift: ``nmcli`` (fabric), ``tuning`` (node clean-ups) and ``memory``
    (compaction).
    """
    user = SUDOERS_SENTINEL_USER
    return {
        "nmcli": render_network_sudoers(user),
        "tuning": render_tuning_sudoers(user),
        "memory": render_memory_sudoers(user),
    }


def substitute_unit_template(
    template: str, *, user: str, uid: int, home: str, control: str
) -> str:
    """What the script's ``sed`` does, for the test that holds it to the SSH path."""
    return (
        template.replace("@AGENT_USER@", user)
        .replace("@AGENT_UID@", str(uid))
        .replace("@AGENT_HOME@", home)
        .replace("@CONTROL@", control)
    )


def render_network_sudoers(user: str) -> str:
    """A drop-in granting the agent user passwordless ``nmcli``, scoped to the
    four ``connection`` verbs the fabric applier actually issues.

    Host network configuration needs root, and the agent runs rootless. Rather
    than run the agent as root, or grant it ``nmcli`` outright — root ``nmcli``
    with an arbitrary argument is a privilege-escalation surface in its own
    right (``connection edit``'s shell, ``connection import`` of a VPN plugin,
    ``general``, ``device``, ...) — it is given passwordless sudo for exactly
    the sub-commands ``agent/src/executor/fabric.rs`` runs under ``sudo -n``:
    ``connection add`` (a new port profile), ``connection modify`` (updating
    an existing one, and quieting a competing profile's autoconnect),
    ``connection up`` and ``connection down``. Everything after the verb —
    connection name, addresses, MTU — is data the plan computes per port and
    can't be pinned to a literal the way ``render_sudoers`` pins a unit name,
    so the verb is the security boundary here; sudoers matches a command's
    full argument vector with shell-style globbing where ``*`` also matches
    spaces (see ``sudoers(5)``, WILDCARDS), so ``connection add *`` covers the
    whole rest of that line without reopening any other ``nmcli`` subcommand.
    The agent's own code refuses to run anything but these ``nmcli connection``
    calls this way, so this is the OS-level half of a two-layer allowlist.
    """
    if not _POSIX_USERNAME.fullmatch(user):
        raise BootstrapError(
            f"{user!r} is not a username this can write a sudoers rule for; "
            "expected letters, digits, and any of '_', '-', '.', '$'"
        )
    verbs = ", ".join(
        f"/usr/bin/nmcli connection {verb} *"
        for verb in ("add", "modify", "up", "down")
    )
    return (
        "# Installed by spark-pulse. Covers connection add/modify/up/down —\n"
        "# what agent/src/executor/fabric.rs issues under sudo -n — and\n"
        "# nothing else: no other nmcli object, no shell, no arbitrary command.\n"
        f"{user} ALL=(root) NOPASSWD: {verbs}\n"
    )


#: The two kernel knobs ``CompactMemory`` writes. Exact paths, never a glob.
MEMORY_SYSCTL_PATHS = (
    "/proc/sys/vm/drop_caches",
    "/proc/sys/vm/compact_memory",
)


def render_memory_sudoers(user: str) -> str:
    """A drop-in letting the agent user write the two kernel memory knobs.

    ``CompactMemory`` folds free memory back into large blocks before a run
    starts: ``echo 3 > /proc/sys/vm/drop_caches`` then
    ``echo 1 > /proc/sys/vm/compact_memory``. Both files are root-writable only
    and the agent is rootless, and a shell redirect cannot be granted to sudo
    (it is the unprivileged shell that opens the file). ``tee`` can: the agent
    runs ``sudo -n /usr/bin/tee <path>`` with the value on stdin and discards
    stdout, the one idiom that puts root on the *open* of a single file.

    The boundary is the argument vector. A sudoers command spec with arguments
    and no wildcard matches that exact argv and nothing else, so the rule below
    allows ``tee`` on exactly these two ``/proc/sys/vm`` paths and cannot be
    turned into ``tee /etc/...``: there is deliberately no ``*`` here, unlike
    the nmcli rule whose connection names are data.
    """
    if not _POSIX_USERNAME.fullmatch(user):
        raise BootstrapError(
            f"{user!r} is not a username this can write a sudoers rule for; "
            "expected letters, digits, and any of '_', '-', '.', '$'"
        )
    commands = ", ".join(f"/usr/bin/tee {path}" for path in MEMORY_SYSCTL_PATHS)
    return (
        "# Installed by spark-pulse. Lets the agent compact memory before a run:\n"
        "# tee on exactly these two /proc/sys/vm files, with no wildcard, so no\n"
        "# other path, no shell and no other command.\n"
        f"{user} ALL=(root) NOPASSWD: {commands}\n"
    )


def render_tuning_sudoers(user: str) -> str:
    """A drop-in letting the doctor apply and undo the node clean-ups unprompted.

    The doctor treats a peer over SSH with the sudo password it is given, so
    nothing here is *required*; this makes the same commands passwordless, for
    exactly the argv the catalogue in :mod:`spark_pulse.agent.node_tuning` can
    run and nothing wider. Each line is one literal command — ``systemctl
    disable --now bluetooth.service``, ``systemctl enable --now
    bluetooth.service``, ``set-default multi-user.target`` and its undo,
    ``tee`` on the one sysctl file, ``sysctl -w`` with the two values, ``rm -f``
    of that file — with no wildcard. That is the opposite choice from the nmcli
    rule, whose connection names are data: here every argument is known in
    advance, so every argument is pinned. ``systemctl *`` would be root over
    every unit on the machine, which is the one thing this must not be.

    A sudoers command spec with arguments and no wildcard matches that exact
    argument vector. Nothing in it can disable a unit this module does not name,
    write another file under ``/etc``, or set another sysctl.

    It grants the *ability*; it never runs anything. Applying a tuning is an
    operator's click on the node page, per node and per item.
    """
    from spark_pulse.agent import node_tuning

    if not _POSIX_USERNAME.fullmatch(user):
        raise BootstrapError(
            f"{user!r} is not a username this can write a sudoers rule for; "
            "expected letters, digits, and any of '_', '-', '.', '$'"
        )
    lines = "".join(
        f"{user} ALL=(root) NOPASSWD: {command}\n"
        for command in node_tuning.sudoers_commands()
    )
    return (
        "# Installed by spark-pulse. Lets the doctor apply and undo the node\n"
        "# clean-ups an operator asks for: one literal command per line, with no\n"
        "# wildcard, so no other unit, no other file and no other sysctl.\n"
        f"{lines}"
    )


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
    render: Callable[[str], str]
    #: The concession's key, its noun in a sentence, what is lost without it
    #: (and, when it differs, what is lost until a declined one is accepted),
    #: why root is asked, and the note on success.
    concession: str
    label: str
    lost: str
    why: str
    note: str
    lost_declined: str = ""
    #: What the control node cannot do without it, for a scope that cannot
    #: write one.
    feature: str = ""


SUDOERS_DROPINS: tuple[SudoersDropin, ...] = (
    SudoersDropin(
        name="nmcli",
        filename="spark-pulse-agent-nmcli",
        render=render_network_sudoers,
        concession="fabric-sudoers",
        label="nmcli",
        lost="the fabric cannot be configured through this node's agent",
        lost_declined="the fabric cannot be configured through this node's agent until it is",
        why="grant the agent passwordless nmcli for fabric config",
        note="passwordless nmcli for fabric config",
        feature="configuring the fabric",
    ),
    SudoersDropin(
        name="memory",
        filename="spark-pulse-agent-memory",
        render=render_memory_sudoers,
        concession="memory-sudoers",
        label="memory",
        lost="memory cannot be compacted before a run through this node's agent",
        lost_declined="memory cannot be compacted before a run through this node's agent until it is",
        why="let the agent compact memory before a run",
        note="memory compaction before a run",
        feature="compacting memory before a run",
    ),
    SudoersDropin(
        name="tuning",
        filename="spark-pulse-agent-tuning",
        render=render_tuning_sudoers,
        concession="tuning-sudoers",
        label="node clean-up",
        lost="the doctor needs the sudo password to apply a node clean-up",
        why="let the doctor apply node clean-ups without a password",
        note="node clean-ups through the doctor",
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
) -> list[DropinResult]:
    """Write the three drop-ins for ``user`` on **this** machine: the control
    node, whose agent is a child of the ``spark-pulse`` service and was never
    given one. The one function ``spark-pulse install`` calls, and the one the
    helper's install (#250) and the install roles (#289) call too.

    Each file is rendered by the same ``render_*_sudoers`` a peer's install uses,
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
            content = dropin.render(user)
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
    (:func:`spark_pulse.agent.helper_install.with_existing_switch`).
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


def render_sudoers(user: str, *, unit: str = UNIT_NAME) -> str:
    """A drop-in covering three verbs on one unit. Offered, never required.

    Only useful for a *system* install: a user unit needs no elevation to
    start or stop at all, which is why the user scope is preferred.
    """
    # ``user`` is whatever the node's own ``whoami`` said, so it is checked
    # before it becomes a line in a file that grants root. A newline is the
    # obvious escape and was blocked first; it is not the only one. sudoers
    # gives meaning to a comma (another entry in the list), whitespace (the
    # next field), ``%`` (a group), ``+`` (a netgroup), ``\`` (a line
    # continuation) and ``=`` — so the rule is an allowlist of what a POSIX
    # username may contain, not a denylist of what it may not.
    if not _POSIX_USERNAME.fullmatch(user):
        raise BootstrapError(
            f"{user!r} is not a username this can write a sudoers rule for; "
            "expected letters, digits, and any of '_', '-', '.', '$'"
        )
    _single_line(unit, "a unit name")
    verbs = ", ".join(
        f"/usr/bin/systemctl {verb} {unit}" for verb in ("start", "stop", "restart")
    )
    return (
        "# Installed by spark-pulse. Covers start/stop/restart of one unit and\n"
        "# nothing else — no shell, no arbitrary systemctl, no other unit.\n"
        f"{user} ALL=(root) NOPASSWD: {verbs}\n"
    )


# ── The install ─────────────────────────────────────────────────────────────


@dataclass
class AgentInstallation:
    """A node's installed agent, as the installer left it."""

    paths: InstallPaths
    node_id: str
    bundle_name: str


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
        keypair = control_plane_keypair(server)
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
            await _install_public_key(session, control_plane_keypair(server))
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
        trust_host_key_for(host, host_key, port=port, report=installed)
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

    chosen, reason = _choose_scope(caps, scope)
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
    if (
        install_helper
        and paths.scope == "user"
        and caps.uid != 0
        and _helper_build(bundle, target, caps) is not None
    ):
        needs = needs + [
            (
                "install the privileged helper's root services",
                "install -m 0644 -o root -g root",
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
                session, runner, caps, paths, report, bundle, target, force_helper
            )
        report.connected = await _wait_connected(
            server, installation.node_id, connect_timeout
        )
        if report.connected:
            report.note(f"{installation.node_id} is connected")
        else:
            report.concede(
                "dial-home",
                f"the agent was installed and started but {installation.node_id} "
                "has not appeared in the hub",
                "check that the node can reach "
                f"{control_host}:{server.session_port}, and read "
                f"`{paths.systemctl} status {paths.unit_name}` on the node",
            )
        return report
    finally:
        runner.drop()
        report.privileged_calls = [asdict(call) for call in runner.calls]


def _helper_build(
    bundle: AgentBundle | None, target: str, caps: NodeCapabilities
) -> Any:
    """The helper binary this control plane ships for the node, or ``None``."""
    agent_target = (
        (bundle.target if bundle is not None else "")
        or target
        or target_for_machine(caps.machine)
    )
    return helper_binary(agent_target)


async def _install_helper(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: InstallReport,
    bundle: AgentBundle | None,
    target: str,
    force_helper: bool = False,
) -> None:
    """Install the helper's root units after the agent (#250), recording the
    outcome on ``report.helper``. Never raises: a node with no root, or an
    architecture with no helper build, is ``skipped`` with the reason."""
    from spark_pulse.agent import helper_install

    cost = "no eBPF telemetry or privileged repairs on this node"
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
        binary_path = _helper_build(bundle, target, caps)
        if binary_path is None:
            skipped(
                "this control plane ships no helper build for "
                f"{caps.machine or 'this architecture'}"
            )
            return
        if caps.uid == 0 or paths.scope == "system":
            # A system unit has no `User=`: the agent *is* root, and the helper
            # answers exactly one agent uid, so it would hand root to the agent.
            skipped("the agent runs as root (system unit)")
            return
        got = await session.run("id -gn", timeout=15)
        group = got.stdout.strip() if got.ok else ""
        if not group:
            skipped("could not read the agent's group")
            return

        def build() -> Any:
            # Read once, off the event loop; the plan keeps the bytes and the
            # digest, nothing reads the file again.
            return helper_install.plan_install(
                binary_path.read_bytes(),
                user=caps.user,
                group=group,
                uid=caps.uid,
                home=caps.home or f"/home/{caps.user}",
                version=helper_install.shipped_version(binary_path),
            )

        plan = await asyncio.to_thread(build)
        outcome = await helper_install.install_over_session(
            session,
            runner,
            plan,
            staging=paths.staging,
            force=force_helper,
        )
    except Exception as exc:  # incl. HelperUnitError, OSError, a dead transport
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
        report.note(f"helper: {outcome['status']} ({plan.sha12})")
        if outcome.get("note"):
            report.concede(
                "helper",
                f"helper: {outcome['note']}",
                "an older helper would not be refused over a newer one here",
            )


def _choose_scope(caps: NodeCapabilities, requested: str) -> tuple[str, str]:
    """The least-privilege install that works, or a named refusal.

    Preference order, from §3.1's spirit rather than its letter: a user unit
    needing no root at all; a user unit plus one privileged call to enable
    lingering; a system unit. An explicitly requested scope is never silently
    downgraded.
    """
    if requested not in ("auto", "user", "system"):
        raise BootstrapError(f"unknown install scope {requested!r}")

    user_possible = caps.user_manager and not caps.is_root
    system_possible = caps.system_manager and (
        caps.is_root or caps.sudo.permitted and not caps.sudo.requiretty
    )

    if requested == "user":
        if not user_possible:
            raise BootstrapError(
                "a user unit was asked for, but "
                + (
                    "the login user is root, which has no user manager to run it"
                    if caps.is_root
                    else "no systemd --user manager is answering on this node"
                )
                + "; nothing was installed"
            )
        return "user", _user_scope_reason(caps)
    if requested == "system":
        if not system_possible:
            raise BootstrapError(
                "a system unit was asked for, but "
                + (
                    "the system manager is not answering"
                    if not caps.system_manager
                    else caps.sudo.detail or "this user cannot elevate"
                )
                + "; nothing was installed"
            )
        return "system", "the operator asked for a system unit"

    if user_possible:
        return "user", _user_scope_reason(caps)
    if system_possible:
        return "system", (
            "the login user is root"
            if caps.is_root
            else "no systemd --user manager is answering, so a system unit it is"
        )
    raise BootstrapError(
        "this node can host neither a user unit (no systemd --user manager) nor "
        "a system unit ("
        + (caps.sudo.detail or "no way to elevate")
        + "); nothing was installed"
    )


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
    if paths.scope == "system":
        needs.append(("write and start a system unit", "systemctl daemon-reload"))
    return needs


async def _apply_capability_repairs(
    session: NodeSession,
    caps: NodeCapabilities,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    report: InstallReport,
) -> None:
    """Obtain what is missing where we can; record what we could not."""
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
        target = target or target_for_machine(caps.machine)
        if not target:
            raise MissingAgentBinary(
                f"{caps.hostname or 'this node'} is {caps.machine or 'of an unknown architecture'}"
                f", and spark-pulse ships an agent only for "
                f"{', '.join(sorted(TARGETS))}; nothing was installed"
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
    await _ship_bundle(session, runner, paths, bundle, report)

    if converge_on:
        node_id = converge_on
    else:
        node_id = await _enrol(
            server,
            session,
            paths=paths,
            report=report,
            control_host=control_host,
            name=name,
            node_id=node_id,
        )

    await _write_unit(session, runner, paths, control_host, server, name, report)
    if offer_sudoers and paths.scope == "system":
        await _write_sudoers(session, runner, paths, caps, report)
    # The fabric is configured through the agent, which needs root for nmcli;
    # grant exactly that when the caller opted in (the browser onboarding does).
    # Off by default so a node that needs no elevation still takes none.
    if offer_sudoers:
        for dropin in SUDOERS_DROPINS:
            await _write_dropin(session, runner, paths, caps, report, dropin)
    await _start_unit(session, runner, paths, report)
    return AgentInstallation(paths=paths, node_id=node_id, bundle_name=bundle.name)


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


async def _ship_bundle(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    bundle: AgentBundle,
    report: InstallReport,
) -> None:
    target = f"{paths.install_root}/{bundle.name}"
    # Staging is always the login user's own: uploads go over SFTP as that
    # user, and a root-owned staging directory would make them fail in a way
    # that reads as a transport error rather than a permissions one.
    staged = await session.run(
        f"mkdir -p -m 0700 {shlex.quote(paths.staging)}", timeout=30
    )
    if not staged.ok:
        raise BootstrapError(
            f"could not create {paths.staging}: {staged.stderr.strip()[:200]}"
        )
    await _mkdir(session, runner, paths, [target], mode=0o755)
    remote_tar = f"{paths.staging}/{bundle.name}.tar.gz"
    await session.upload(bundle.data, remote_tar, mode=0o600)
    extract = await _run_scoped(
        session,
        runner,
        paths,
        f"tar -xzf {shlex.quote(remote_tar)} -C {shlex.quote(target)}",
        why="unpack the agent bundle",
        timeout=180,
    )
    if not extract.ok:
        raise BootstrapError(
            f"unpacking the agent bundle failed: {extract.stderr.strip()[:400]}"
        )
    await _run_scoped(
        session,
        runner,
        paths,
        f"ln -sfn {shlex.quote(bundle.name)} {shlex.quote(paths.install_root)}/current",
        why="point 'current' at the new bundle",
    )
    report.note(f"unpacked {bundle.name} ({bundle.size} bytes) into {target}")

    verify = await _run_scoped(
        session,
        runner,
        paths,
        f"{shlex.quote(paths.launcher)} {VERIFY_COMMAND}",
        why="verify the bundle imports on this node",
        timeout=120,
    )
    if not verify.ok:
        raise BootstrapError(
            "the agent bundle does not import on this node — most often a "
            "grpcio or cryptography extension built for a different CPython. "
            "Nothing has been started. The node said: "
            f"{(verify.stderr or verify.stdout).strip()[:400]}"
        )
    report.note("the bundle imports cleanly on the node")


async def _enrol(
    server: ControlPlaneServer,
    session: NodeSession,
    *,
    paths: InstallPaths,
    report: InstallReport,
    control_host: str,
    name: str,
    node_id: str = "",
) -> str:
    """Mint, deliver, redeem, shred, invalidate. Steps 5, 7 and 8 of §3.1."""
    token = server.mint_token(name, node_id=node_id)
    token_file = f"{paths.staging}/token"
    bundle_file = f"{paths.staging}/ca.pem"
    try:
        async with enrollment_window(server):
            # A file, not an argument. `ps` on the node would show an argv.
            await session.upload(f"{token}\n".encode(), token_file, mode=0o600)
            await session.upload(server.trust_bundle_pem, bundle_file, mode=0o644)
            result = await session.run(
                " ".join(
                    [
                        shlex.quote(paths.launcher),
                        "--enroll-only",
                        "--control",
                        shlex.quote(f"{control_host}:{server.session_port}"),
                        "--enroll-target",
                        shlex.quote(f"{control_host}:{server.enrollment_port}"),
                        "--token-file",
                        shlex.quote(token_file),
                        "--trust-bundle",
                        shlex.quote(bundle_file),
                        "--pin",
                        shlex.quote(server.trust_bundle_pin),
                        "--dir",
                        shlex.quote(paths.identity_dir),
                        "--name",
                        shlex.quote(name),
                    ]
                ),
                timeout=120,
            )
            # Spent or not, this install's token ends before the window does.
            server.revoke_token(token)
    finally:
        # Whatever happened, the token stops being usable and stops existing on
        # the node. §3.1 step 8, and it runs on the failure path too. The
        # revoke comes first: a node that cannot run the shred must not leave
        # the token live.
        server.revoke_token(token)
        await session.run(
            f"shred -u {shlex.quote(token_file)} 2>/dev/null || "
            f"rm -f {shlex.quote(token_file)}",
            timeout=30,
        )

    if result.returncode == 2:
        # The agent's own loud refusal, surfaced rather than retried.
        raise ExistingIdentity(
            f"the agent on {report.host} refused to enrol: "
            f"{(result.stderr or result.stdout).strip()[:400]}",
            directory=paths.identity_dir,
        )
    if not result.ok:
        raise BootstrapError(
            f"enrolment failed on {report.host}: "
            f"{(result.stderr or result.stdout).strip()[:400]}"
        )
    identity = await _read_identity(session, paths.identity_dir)
    node_id = str((identity or {}).get("node_id") or "")
    if not node_id:
        raise BootstrapError(
            "enrolment reported success but wrote no identity to "
            f"{paths.identity_dir}"
        )
    report.note(f"enrolled as {node_id}")
    return node_id


async def _write_unit(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    control_host: str,
    server: ControlPlaneServer,
    name: str,
    report: InstallReport,
) -> None:
    unit = render_unit(paths, f"{control_host}:{server.session_port}", node_name=name)
    await _mkdir(session, runner, paths, [paths.unit_dir], mode=0o755)
    if paths.scope == "user":
        await session.upload(unit.encode(), paths.unit_path, mode=0o644)
    else:
        staged = f"{paths.staging}/{paths.unit_name}"
        await session.upload(unit.encode(), staged, mode=0o644)
        await runner.run(
            f"install -m 0644 {shlex.quote(staged)} {shlex.quote(paths.unit_path)}",
            why="write the system unit",
        )
    report.note(f"wrote {paths.unit_path}")


async def _write_dropin(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    caps: NodeCapabilities,
    report: InstallReport,
    dropin: "SudoersDropin",
) -> None:
    """One of the agent's scoped sudoers drop-ins, over the bootstrap session.

    Staged, parsed with ``visudo -cf``, then installed with ``install`` — never
    an ``echo`` and never an argument, exactly as the unit sudoers is. A node
    where one cannot be installed still enrols and runs containers; only what
    the drop-in grants is unavailable, which is said as a concession.
    :func:`write_agent_dropins` is the same three files written on this machine
    (the control node, which is not reached over SSH).
    """
    path = f"{SUDOERS_DIR}/{dropin.filename}"
    staged = f"{paths.staging}/sudoers-{dropin.name}"
    await session.upload(dropin.render(caps.user).encode(), staged, mode=0o600)
    check = await session.run(f"visudo -cf {shlex.quote(staged)}", timeout=30)
    if not check.ok:
        report.concede(
            dropin.concession,
            f"the {dropin.label} sudoers drop-in did not parse: {(check.stderr or check.stdout).strip()[:200]}",
            dropin.lost,
        )
        return
    try:
        result = await runner.run(
            f"install -m 0440 -o root -g root {shlex.quote(staged)} {shlex.quote(path)}",
            why=dropin.why,
        )
    except SudoDeclined as exc:
        report.concede(
            dropin.concession,
            f"the {dropin.label} sudoers drop-in was not installed: {exc.reason}",
            dropin.lost_declined or dropin.lost,
        )
        return
    if result.ok:
        report.note(f"installed {path} ({dropin.note})")
    else:  # pragma: no cover - defensive
        report.concede(
            dropin.concession,
            f"writing {path} failed: {result.stderr.strip()[:200]}",
            dropin.lost,
        )


async def _write_sudoers(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    caps: NodeCapabilities,
    report: InstallReport,
) -> None:
    """Offer the narrow drop-in. Staged as a file, checked, then installed.

    Never a remote ``echo`` and never an argument: the content is uploaded to
    staging as the login user, ``visudo -cf`` is asked whether it parses, and
    only then is it moved into place. A sudoers file that does not parse locks
    the operator out of sudo entirely, so the check is not optional.
    """
    path = "/etc/sudoers.d/spark-pulse-agent"
    staged = f"{paths.staging}/sudoers"
    await session.upload(render_sudoers(caps.user).encode(), staged, mode=0o600)
    check = await session.run(f"visudo -cf {shlex.quote(staged)}", timeout=30)
    if not check.ok:
        report.concede(
            "sudoers",
            f"the sudoers drop-in did not parse: {(check.stderr or check.stdout).strip()[:200]}",
            "restarting the agent will keep asking for a password",
        )
        return
    try:
        result = await runner.run(
            f"install -m 0440 -o root -g root {shlex.quote(staged)} {shlex.quote(path)}",
            why="install the scoped sudoers drop-in",
        )
    except SudoDeclined as exc:
        report.concede(
            "sudoers",
            f"the scoped sudoers drop-in was not installed: {exc.reason}",
            "restarting the agent will keep asking for a password",
        )
        return
    if result.ok:
        report.note(f"installed {path} (systemctl start/stop/restart of one unit)")
    else:  # pragma: no cover - defensive
        report.concede(
            "sudoers",
            f"writing {path} failed: {result.stderr.strip()[:200]}",
            "restarting the agent will keep asking for a password",
        )


async def _start_unit(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    report: InstallReport,
) -> None:
    await _run_scoped(
        session, runner, paths, f"{paths.systemctl} daemon-reload", why="reload systemd"
    )
    enabled = await _run_scoped(
        session,
        runner,
        paths,
        f"{paths.systemctl} enable {paths.unit_name}",
        why="enable the agent to start at boot",
        timeout=60,
    )
    if not enabled.ok:
        raise BootstrapError(
            f"enabling {paths.unit_name} failed: "
            f"{(enabled.stderr or enabled.stdout).strip()[:400]}"
        )
    # `restart`, not `enable --now`: on a reinstall over a *running* agent,
    # `enable --now` is a no-op and the old binary keeps running — the newly
    # unpacked bundle never takes effect until something restarts the unit.
    # `restart` starts it if stopped and replaces it if running, so a reinstall
    # actually swaps the binary.
    result = await _run_scoped(
        session,
        runner,
        paths,
        f"{paths.systemctl} restart {paths.unit_name}",
        why="start (or restart) the agent onto the installed bundle",
        timeout=60,
    )
    if not result.ok:
        raise BootstrapError(
            f"starting {paths.unit_name} failed: "
            f"{(result.stderr or result.stdout).strip()[:400]}"
        )
    report.note(f"started {paths.unit_name}")


# ── Uninstall, remove, re-enrol ─────────────────────────────────────────────


async def uninstall_agent_keep_identity(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None = None,
    sudo_password_prompt: Prompt | None = None,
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
    )


async def remove_node_and_identity(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None = None,
    sudo_password_prompt: Prompt | None = None,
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
    )


async def _tear_down(
    server: ControlPlaneServer,
    access: NodeAccess,
    *,
    connector: Connector | None,
    sudo_password_prompt: Prompt | None,
    destroy_identity: bool,
) -> InstallReport:
    session = await open_node_session(server, access, connector=connector)
    report = InstallReport(host=access.host, username=access.username)
    try:
        caps = await probe_node(session, username=access.username)
        report.capabilities = caps.to_dict()
        paths = await detect_installation(session, caps)
        if paths is None:
            report.note("no spark-pulse agent unit found on this node")
            return report
        report.scope = paths.scope
        report.identity_dir = paths.identity_dir
        report.unit_path = paths.unit_path

        runner = PrivilegedRunner(session, caps)
        if paths.scope == "system" and not runner.can("true"):
            supplied = (
                await sudo_password_prompt(f"sudo password for {access.username}")
                if sudo_password_prompt is not None
                else None
            )
            runner.offer_password(supplied)

        identity = await _read_identity(session, paths.identity_dir)
        node_id = str((identity or {}).get("node_id") or "")
        report.node_id = node_id

        await _run_scoped(
            session,
            runner,
            paths,
            f"{paths.systemctl} disable --now {paths.unit_name}",
            why="stop and disable the agent",
            timeout=60,
        )
        await _run_scoped(
            session,
            runner,
            paths,
            f"rm -f {shlex.quote(paths.unit_path)}",
            why="remove the unit file",
        )
        await _run_scoped(
            session,
            runner,
            paths,
            f"{paths.systemctl} daemon-reload",
            why="reload systemd",
        )
        await _run_scoped(
            session,
            runner,
            paths,
            f"rm -rf {shlex.quote(paths.install_root)} {shlex.quote(paths.staging)}",
            why="remove the agent bundle",
        )
        report.note(f"removed {paths.install_root} and {paths.unit_path}")

        if destroy_identity:
            await _run_scoped(
                session,
                runner,
                paths,
                f"rm -rf {shlex.quote(paths.identity_dir)}",
                why="wipe the node identity",
            )
            if node_id:
                server.ledger.remove(node_id)
            report.note(
                f"wiped {paths.identity_dir}"
                + (f" and forgot {node_id}" if node_id else "")
                + "; this node must be enrolled again to rejoin"
            )
        else:
            report.note(
                f"kept {paths.identity_dir}; installing again rejoins as "
                f"{node_id or 'the same node'}"
            )
        report.privileged_calls = [asdict(call) for call in runner.calls]
        return report
    finally:
        await session.close()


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
    return await install_agent(
        server,
        host=access.host,
        username=access.username,
        control_host=control_host,
        name=name or access.host,
        port=access.port,
        connector=connector,
        private_key=access.private_key or control_plane_keypair(server).private_openssh,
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
    for scope in ("user", "system"):
        paths = paths_for(scope, caps)
        found = await session.run(
            f"test -e {shlex.quote(paths.unit_path)} || "
            f"test -e {shlex.quote(paths.install_root)}",
            timeout=20,
        )
        if found.ok:
            return paths
    return None


async def _mkdir(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    directories: list[str],
    *,
    mode: int,
) -> None:
    quoted = " ".join(shlex.quote(d) for d in directories)
    await _run_scoped(
        session,
        runner,
        paths,
        f"mkdir -p -m {mode:04o} {quoted}",
        why="create the agent directories",
    )


async def _run_scoped(
    session: NodeSession,
    runner: PrivilegedRunner,
    paths: InstallPaths,
    command: str,
    *,
    why: str,
    timeout: float = 60.0,
):
    """Run a command with elevation only when the scope actually needs it.

    A user-scope install runs everything as the login user, which is the whole
    reason it is preferred: there is nothing here for a sudo prompt to attach
    to.
    """
    if paths.scope == "user":
        return await session.run(command, timeout=timeout)
    return await runner.run(command, why=why, timeout=timeout)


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
