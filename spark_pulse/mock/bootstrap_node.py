"""A node you can install an agent onto, without a node.

``mock/node_service.py`` simulates *docker over SSH* for an already-enrolled
cluster. This simulates the machine underneath that: a filesystem, a login, a
sudo policy, a Docker socket, systemd (system and user), lingering, and a
``python3`` that really runs the agent. It exists because every interesting
thing about the SSH installer is a *configuration* — a user in ``docker`` or
not, lingering on or off, sudo passwordless or scoped or absent — and the only
honest way to test a matrix of configurations is to be able to build one.

Three things make it worth more than a stack of mocks:

* **The filesystem is real.** Each node owns a temporary directory that stands
  in for ``/``. Uploads land in it, ``tar -xzf`` actually unpacks the bundle
  the installer actually built, and the identity the agent writes is a real
  identity on disk that a later install genuinely finds.
* **The agent is real.** ``systemctl enable --now`` reads the unit file the
  installer wrote, parses its ``ExecStart``, and runs the real
  :mod:`spark_pulse.mock.agent_node` against
  the real :class:`ControlPlaneServer` over real mTLS on loopback. "Installed →
  enrolled → connected" is therefore end to end, not three mocks agreeing.
* **Every command is recorded with its stdin kept separate.** That is what
  makes "the password never appears in argv" a test rather than a comment: the
  assertion reads :attr:`SimulatedNode.commands` and finds the password in no
  ``command`` field, only in the stdin of a ``sudo -S``.

The shell here understands ``&&``, ``||``, ``;``, ``|``, ``>``/``>>`` and
``2>/dev/null`` and about twenty verbs. It is deliberately small: if the
installer needs a command this cannot run, that is a signal the installer is
doing something too clever to be understood on a node at 3am, and the fix
belongs there rather than here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import plistlib
import re
import shlex
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from spark_pulse.agent import node_tuning
from spark_pulse.mock import node_signals
from spark_pulse.mock.node_signals import FaultInjectors, NodeSignals
from spark_pulse.agent.bootstrap_transport import (
    AuthFailed,
    BootstrapError,
    HostKey,
    RootPasswordBootstrap,
    RunResult,
    Unreachable,
    keypair_from_private_pem,
)

__all__ = [
    "InProcessAgentRunner",
    "agent_stub_handler",
    "SimulatedFleet",
    "SimulatedNode",
    "SimulatedSession",
    "SimulatedUser",
    "SudoPolicy",
    "skewed_pair",
    "SystemUnit",
    "UnitState",
    "spark_like_node",
]


# ── The node's configuration ────────────────────────────────────────────────


@dataclass
class SudoPolicy:
    """What ``sudo`` does for one user.

    ``mode`` is the whole matrix: ``none`` (not a sudoer), ``nopasswd``
    (``NOPASSWD: ALL``), ``password`` (a sudoer who must authenticate), and
    ``scoped`` (``NOPASSWD`` for :attr:`commands` and a password for anything
    else). ``scoped`` is the one most likely to be misread as "sudo works".
    """

    mode: str = "password"
    commands: tuple[str, ...] = ()
    #: The password sudo will accept. ``None`` means the login password.
    password: str | None = None


@dataclass
class SimulatedUser:
    name: str
    uid: int = 1000
    password: str | None = None
    authorized_keys: set[str] = field(default_factory=set)
    groups: tuple[str, ...] = ("adm", "sudo")
    sudo: SudoPolicy = field(default_factory=SudoPolicy)

    @property
    def sudo_password(self) -> str | None:
        return self.sudo.password if self.sudo.password is not None else self.password


@dataclass
class UnitState:
    name: str
    enabled: bool = False
    active: bool = False
    scope: str = "user"
    exec_start: str = ""
    #: The task running the agent this unit started, if it dialled home.
    task: asyncio.Task | None = None
    #: The session that agent is holding. Closed *before* the task is
    #: cancelled: a coroutine being cancelled cannot reliably await, and a
    #: gRPC stream that is not closed leaves the node connected after its unit
    #: has been stopped — which makes "the agent is not running" untestable.
    session: Any = None


@dataclass
class SystemUnit:
    """A unit the OS ships, as the doctor's node clean-ups see it.

    Kept apart from :class:`UnitState`, which is the agent's own unit and runs
    a real agent task: these only hold the three facts ``systemctl`` reports
    and the doctor changes.
    """

    name: str
    enabled: bool = True
    active: bool = True
    memory_bytes: int | None = None


class SimulatedNode(FaultInjectors):
    """One machine: a filesystem, logins, systemd, docker and a sudo policy."""

    def kill_agent(self) -> None:
        """The agent dies without systemd stopping it. Ungracefully.

        The difference from ``systemctl stop`` matters and is the reason this
        exists: a stopped unit closes its session, so the control plane reads a
        clean end. A process that is killed does not, so the control plane sees
        a stream that simply stops — which is the state the doctor exists for
        and the one a test cannot produce by asking politely.
        """
        for unit in self.units.values():
            session, unit.session = unit.session, None
            if session is not None:
                session.abandon()
            task, unit.task = unit.task, None
            unit.active = False
            if task is not None:
                task.cancel()

    def __init__(
        self,
        host: str,
        root: Path,
        *,
        users: dict[str, SimulatedUser] | None = None,
        hostname: str = "",
        #: What ``uname -m`` answers: the architecture the installer picks the
        #: agent binary for (#170).
        machine: str = "aarch64",
        #: What ``uname -s`` answers.
        system: str = "Linux",
        host_key_blob: bytes | None = None,
        reachable: bool = True,
        permit_root_login: str = "prohibit-password",
        docker_running: bool = True,
        docker_socket_users: set[str] | None = None,
        docker_version: str = "29.2.1",
        #: The last ~20 lines ``journalctl -u docker`` would show, for a node
        #: whose daemon is down. Empty means a generic crash with no known
        #: signature; a test sets this to reproduce a specific one (e.g. the
        #: buildkit-database corruption the doctor recognises).
        docker_journal_tail: str = "",
        #: Whether reading the journal is refused, the way it is on a node
        #: where the login user is in neither ``systemd-journal`` nor ``adm``.
        docker_journal_denied: bool = False,
        linger: dict[str, bool] | None = None,
        loginctl: bool = True,
        linger_settable: bool = True,
        user_manager: bool = True,
        system_manager: bool = True,
        python_version: str = "Python 3.12.3",
        python_path: str = "/usr/bin/python3",
        requiretty: bool = False,
        agent_dials_home: bool = True,
        can_reach_control_plane: bool = True,
        free_bytes: int = 400 * 1024**3,
        clock_skew: float = 0.0,
        #: Directories holding entries the login user does not own, and how
        #: many — the state every install that deployed before 1.28.2 is in,
        #: when engines wrote the operator's caches as root. Ownership is not
        #: something a temporary directory on somebody's laptop can have, so
        #: it is modelled here rather than made.
        foreign_owned: dict[str, int] | None = None,
        #: What kind of machine this is, for the desktop services DGX OS ships
        #: (:mod:`spark_pulse.mock.profiles`). ``None`` is a bare server: no
        #: desktop, a multi-user default target and no watermark boost file.
        profile: Any = None,
        agent_runner: Callable[..., Awaitable[RunResult]] | None = None,
    ):
        self.host = host
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.hostname = hostname or host.replace(".", "-")
        self.machine = machine
        self.system = system
        self.users = users or {}
        self.host_key_blob = host_key_blob or f"ssh-ed25519-blob-{host}".encode()
        self.reachable = reachable
        self.permit_root_login = permit_root_login
        self.docker_running = docker_running
        self.docker_socket_users = (
            docker_socket_users
            if docker_socket_users is not None
            else {u for u in self.users}
        )
        self.docker_version = docker_version
        self.docker_journal_tail = docker_journal_tail
        self.docker_journal_denied = docker_journal_denied
        self.linger = linger or {}
        self.loginctl = loginctl
        self.linger_settable = linger_settable
        self.user_manager = user_manager
        self.system_manager = system_manager
        self.python_version = python_version
        self.python_path = python_path
        self.requiretty = requiretty
        self.agent_dials_home = agent_dials_home
        #: Whether the node's own python can open a socket to the control
        #: plane. The doctor asks the *node*, so this is the node's answer.
        self.can_reach_control_plane = can_reach_control_plane
        self.free_bytes = free_bytes
        #: Seconds this node's clock is ahead of the control plane's.
        self.clock_skew = clock_skew
        #: path → how many entries under it somebody else owns. ``chown -R``
        #: clears the ones it covers, which is what makes the doctor's repair
        #: verifiable rather than asserted.
        self.foreign_owned: dict[str, int] = dict(foreign_owned or {})
        self.agent_runner = agent_runner or InProcessAgentRunner()
        #: Whether this node's agent answers ``Diagnose`` (through
        #: :func:`agent_stub_handler`). Off by default: a stub that refuses is
        #: how a test makes an agent that cannot run a check.
        self.answers_diagnose = False
        #: The groups the *running* agent holds, when they differ from the
        #: account's (a group added after it started). ``None``: the same.
        self.agent_groups: tuple[str, ...] | None = None
        #: The agent's context carries the no-new-privileges flag (a unit with
        #: ``NoNewPrivileges``), so every ``sudo`` it runs is refused.
        self.no_new_privileges = False
        #: The sudoers drop-ins the node holds, by name (``nmcli``, ``memory``,
        #: ``tuning``); ``None`` is all three.
        self.agent_dropins: set[str] | None = None
        #: The first line of this machine's ``sudo -V``: what its installer
        #: reads to decide whether the nmcli rule can be written for it. Never
        #: the sudo of the machine the simulation runs on. Empty: it cannot
        #: be read.
        self.sudo_version = "Sudo version 1.9.15p5"
        #: Wrap ``sudo -l``'s command list at this many columns, as sudo does
        #: on a terminal or with a long list (0: one line).
        self.sudo_list_width = 0
        self.units: dict[str, UnitState] = {}
        #: Kernel, memory, journal, GPU, fabric, clock, swap and NVMe answers;
        #: see :mod:`spark_pulse.mock.node_signals` for the injectors.
        #: The hardware profile this machine was built from, if any; the
        #: simulated helper reads the ConnectX ports it can find from it.
        self.profile = profile
        self.signals = NodeSignals.for_profile(profile)

        # ── What DGX OS runs besides the agent (the doctor's clean-ups) ───
        self.system_units: dict[str, SystemUnit] = {}
        self.default_target = "multi-user.target"
        #: ``None`` means there is no snapd; a list is what ``snap list`` shows.
        self.snaps: list[str] | None = None
        if profile is not None:
            self.default_target = profile.default_target
            for name, memory_mib in profile.system_units:
                self.system_units[name] = SystemUnit(
                    name, memory_bytes=memory_mib * 1024 * 1024 or None
                )
            self.snaps = list(profile.snaps) if profile.system_units else None
            cmdline = self.path("/proc/cmdline", "root")
            cmdline.parent.mkdir(parents=True, exist_ok=True)
            cmdline.write_text(profile.cmdline + "\n")
            if profile.watermark_boost is not None:
                knob = self.path("/proc/sys/vm/watermark_boost_factor", "root")
                knob.parent.mkdir(parents=True, exist_ok=True)
                knob.write_text(f"{profile.watermark_boost}\n")
            if profile.swappiness is not None:
                knob = self.path("/proc/sys/vm/swappiness", "root")
                knob.parent.mkdir(parents=True, exist_ok=True)
                knob.write_text(f"{profile.swappiness}\n")
        #: How many times ``systemctl restart user@<uid>.service`` was run —
        #: the bootstrap applies the docker group by restarting the manager.
        self.user_manager_restarts = 0
        #: Containers the agent manages that are running (what the helper's
        #: ``RestartDocker`` asks Docker's socket), and how many times the
        #: helper restarted the daemon (#307).
        self.managed_running = 0
        self.docker_restarts = 0
        #: path -> the account a root ``install -o`` handed it to, so ``test -w``
        #: can tell the agent's staging directory from the root-owned rest (#250).
        self.owners: dict[str, str] = {}
        #: How many times anything ran the installed helper binary. The install
        #: reads versions from files and must leave this at zero (#250).
        self.helper_executions = 0

        # ── The ConnectX fabric, as `netplan` and `nmcli` see it ──────────
        #: netdev → CIDR currently on the port, and its MTU.
        self.addresses: dict[str, str] = {}
        self.mtus: dict[str, int] = {}
        #: NetworkManager's profiles: name → (device, autoconnect, active).
        #: ``None`` means the machine has no NetworkManager at all.
        self.nm_profiles: dict[str, dict[str, Any]] | None = {}
        #: Addresses ``ping`` reaches over the fabric. A peer not here is a
        #: cable that does not go where the plan assumed.
        self.fabric_peers: set[str] = set()
        #: What ``netplan generate`` says, when it refuses. Empty accepts.
        self.netplan_error: str = ""

        #: Every command, with ``stdin`` kept as its own field. The separation
        #: is the point: a secret may appear there and nowhere else.
        self.commands: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        #: How many times sudo actually asked for a password. Per-tty
        #: timestamps mean this is not one per install.
        self.sudo_prompts = 0

    # ── Paths ────────────────────────────────────────────────────────────

    @property
    def host_key(self) -> HostKey:
        return HostKey(
            host=self.host, port=22, algorithm="ssh-ed25519", blob=self.host_key_blob
        )

    def home(self, user: str) -> str:
        return "/root" if user == "root" else f"/home/{user}"

    def path(self, remote: str, user: str) -> Path:
        """A node-absolute path, mapped into this node's temporary root."""
        remote = self.expand(remote, user)
        return self.root / remote.lstrip("/")

    def expand(self, remote: str, user: str) -> str:
        home = self.home(user)
        if remote == "~":
            return home
        if remote.startswith("~/"):
            return home + remote[1:]
        return remote.replace("$HOME", home)

    def authorized_keys(self, user: SimulatedUser) -> set[str]:
        """Keys this user may log in with: the seeded set *and* the real file.

        Both, because a test provisions the set and the installer writes the
        file — and "the installer's key works afterwards" is only a real
        assertion if the login path reads what the installer actually wrote.
        """
        keys = {_key_body(key) for key in user.authorized_keys}
        path = self.path(f"{self.home(user.name)}/.ssh/authorized_keys", user.name)
        if path.exists():
            keys |= {
                _key_body(line.strip())
                for line in path.read_text().splitlines()
                if line.strip()
            }
        return keys

    def read(self, remote: str, user: str = "root") -> bytes:
        return self.path(remote, user).read_bytes()

    def exists(self, remote: str, user: str = "root") -> bool:
        path = self.path(remote, user)
        return path.exists() or path.is_symlink()

    # ── Stopping ─────────────────────────────────────────────────────────

    async def shutdown(self) -> None:
        """Stop anything this node started, so a test leaves no task behind."""
        for unit in self.units.values():
            await _stop_unit(unit)


def spark_like_node(
    host: str,
    root: Path,
    *,
    user: str = "alex",
    password: str = "",
    profile: Any = None,
) -> SimulatedNode:
    """The measured DGX Spark: non-root user, ``docker`` group, linger on,
    sudo present and password-required.

    A convenience for the common case, never a default the tests rely on —
    every dimension is still set explicitly where it is under test.
    """
    account = SimulatedUser(
        name=user,
        uid=1000,
        password=password or None,
        groups=("adm", "sudo", "docker"),
        sudo=SudoPolicy(mode="password"),
    )
    return SimulatedNode(
        host,
        root,
        users={user: account},
        docker_socket_users={user},
        linger={user: True},
        profile=profile,
    )


def skewed_pair(
    root: Path,
    *,
    hosts: tuple[str, str] = ("10.0.0.1", "10.0.0.2"),
    user: str = "alex",
) -> "SimulatedFleet":
    """Two Sparks that differ, for the fleet-skew check: the second runs a
    newer kernel, another driver and toolkit, a different NVMe firmware and a
    Docker storage driver of its own. Everything else is the healthy default."""
    fleet = SimulatedFleet()
    fleet.add(spark_like_node(hosts[0], root / "a", user=user))
    second = fleet.add(spark_like_node(hosts[1], root / "b", user=user))
    second.with_kernel("7.0.0-1019-nvidia").with_driver("590.10.01")
    second.with_toolkit("1.19.0").with_docker_storage("overlay2")
    second.with_nvme(firmware_rev="5B2QJXD7")
    return fleet


# ── The fleet, which is the Connector ───────────────────────────────────────


class SimulatedFleet:
    """A :class:`~spark_pulse.agent.bootstrap_transport.Connector` over nodes.

    ``fail_hosts`` is a mutable set for the same reason
    ``SimulatedDockerSSHClient`` has one: a node can go away *during* an
    install, and that is a case worth reaching.
    """

    def __init__(self, nodes: dict[str, SimulatedNode] | None = None):
        self.nodes: dict[str, SimulatedNode] = dict(nodes or {})
        self.fail_hosts: set[str] = set()

    def add(self, node: SimulatedNode) -> SimulatedNode:
        self.nodes[node.host] = node
        return node

    def __getitem__(self, host: str) -> SimulatedNode:
        return self.nodes[host]

    def _node(self, host: str) -> SimulatedNode:
        node = self.nodes.get(host)
        if node is None or not node.reachable or host in self.fail_hosts:
            raise Unreachable(f"cannot reach {host}: no route to host")
        return node

    async def host_key(
        self, host: str, port: int = 22, *, timeout: float = 10.0
    ) -> HostKey:
        return self._node(host).host_key

    async def connect(
        self,
        host: str,
        username: str,
        *,
        port: int = 22,
        password: str | None = None,
        private_key: bytes | None = None,
        host_key: HostKey | None = None,
        timeout: float = 20.0,
    ) -> SimulatedSession:
        node = self._node(host)
        if host_key is not None and host_key.blob != node.host_key_blob:
            raise BootstrapError(
                f"host key mismatch for {host}: the pinned key is not the one offered"
            )
        user = node.users.get(username)
        if user is None:
            raise AuthFailed(f"{username}@{host} refused the credentials offered")

        if private_key is not None:
            offered = keypair_from_private_pem(private_key).public_openssh
            if _key_body(offered) not in node.authorized_keys(user):
                raise AuthFailed(f"{username}@{host} refused the credentials offered")
        elif password is not None:
            if username == "root" and node.permit_root_login == "prohibit-password":
                raise RootPasswordBootstrap(
                    f"{host} refused a password for root (PermitRootLogin "
                    "prohibit-password)"
                )
            if user.password is None or password != user.password:
                raise AuthFailed(f"{username}@{host} refused the credentials offered")
        else:
            raise AuthFailed(f"{username}@{host} refused the credentials offered")
        return SimulatedSession(node, user)

    async def shutdown(self) -> None:
        for node in self.nodes.values():
            await node.shutdown()


def _key_body(line: str) -> str:
    """An OpenSSH public key without its comment, so comments do not matter."""
    parts = line.split()
    return " ".join(parts[:2]) if len(parts) >= 2 else line


# ── The session, which is the tiny shell ────────────────────────────────────


class SimulatedSession:
    """One login on one node."""

    def __init__(self, node: SimulatedNode, user: SimulatedUser):
        self.node = node
        self.user = user
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def upload(self, data: bytes, remote_path: str, *, mode: int = 0o600) -> None:
        node, user = self.node, self.user
        target = node.path(remote_path, user.name)
        if not _may_write(
            node, user, node.expand(remote_path, user.name), as_root=False
        ):
            raise BootstrapError(f"permission denied writing {remote_path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        node.uploads.append(
            {
                "path": node.expand(remote_path, user.name),
                "mode": mode,
                "size": len(data),
            }
        )

    async def run(
        self, command: str, *, stdin: str | None = None, timeout: float = 60.0
    ) -> RunResult:
        node = self.node
        node.commands.append(
            {"user": self.user.name, "command": command, "stdin": stdin}
        )
        return await self._sequence(command, stdin, as_root=self.user.uid == 0)

    # ── The shell ────────────────────────────────────────────────────────

    async def _sequence(
        self, script: str, stdin: str | None, *, as_root: bool
    ) -> RunResult:
        """``&&``, ``||`` and ``;``, left to right, with the shell's semantics."""
        result = RunResult(0, "", "")
        stdout: list[str] = []
        pending = _split_operators(script)
        skip_until_or = False
        for operator, clause in pending:
            if operator == "&&" and result.returncode != 0:
                continue
            if operator == "||":
                if result.returncode == 0:
                    skip_until_or = True
                    continue
                skip_until_or = False
            elif skip_until_or and operator == "&&":
                continue
            else:
                skip_until_or = False
            result = await self._redirected(clause, stdin, as_root=as_root)
            if result.stdout:
                stdout.append(result.stdout)
        return RunResult(result.returncode, "".join(stdout), result.stderr)

    async def _redirected(
        self, clause: str, stdin: str | None, *, as_root: bool
    ) -> RunResult:
        """One command, honouring ``> file``, ``>> file`` and ``2>/dev/null``."""
        clause = clause.strip()
        quiet = "2>/dev/null" in clause
        clause = clause.replace("2>/dev/null", "").strip()
        append = False
        target = ""
        for marker, is_append in ((">>", True), (">", False)):
            index = clause.rfind(marker)
            if index != -1 and marker not in ("&>",):
                target = clause[index + len(marker) :].strip()
                clause = clause[:index].strip()
                append = is_append
                break
        result = await self._piped(clause, stdin, as_root=as_root)
        if target and target != "/dev/null":
            path = self.node.path(target, self.user.name)
            if not _may_write(
                self.node, self.user, self.node.expand(target, self.user.name), as_root
            ):
                return RunResult(1, "", f"{target}: Permission denied")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a" if append else "w") as handle:
                handle.write(result.stdout)
            result = RunResult(result.returncode, "", result.stderr)
        elif target == "/dev/null":
            result = RunResult(result.returncode, "", result.stderr)
        if quiet:
            result = RunResult(result.returncode, result.stdout, "")
        return result

    async def _piped(
        self, clause: str, stdin: str | None, *, as_root: bool
    ) -> RunResult:
        """``a | b``: each stage's stdout is the next one's stdin.

        Enough of a pipeline for the one shape that needs it — a walk bounded
        by ``head`` and counted by ``wc`` — and no more. The exit status is the
        last stage's, as a shell's is.
        """
        stages = _split_pipeline(clause)
        if len(stages) == 1:
            return await self._one(clause, stdin, as_root=as_root)
        result = RunResult(0, "", "")
        feed = stdin
        for stage in stages:
            result = await self._one(stage, feed, as_root=as_root)
            feed = result.stdout
        return result

    async def _one(self, clause: str, stdin: str | None, *, as_root: bool) -> RunResult:
        try:
            parts = shlex.split(clause)
        except ValueError:
            return RunResult(2, "", f"unparseable: {clause}")
        if not parts:
            return RunResult(0, "", "")

        # `VAR=value cmd` and `umask 077 && ...` style prefixes.
        while parts and ("=" in parts[0] and not parts[0].startswith("/")):
            parts = parts[1:]
        if not parts:
            return RunResult(0, "", "")

        if parts[0] == "sudo":
            return await self._sudo(parts[1:], stdin)

        verb = parts[0]
        signalled = node_signals.answer(
            self.node, parts, privileged=as_root, user=self.user.name
        )
        if signalled is not None:
            return RunResult(*signalled)
        handler = getattr(self, f"_cmd_{Path(verb).name.replace('-', '_')}", None)
        if handler is None:
            if verb.endswith("/spark-pulse-agent") or "spark-pulse-agent" in verb:
                return await self._agent(parts, background=False, stdin=stdin)
            return RunResult(127, "", f"{verb}: command not found")
        return await handler(parts, stdin, as_root)

    # ── sudo ─────────────────────────────────────────────────────────────

    async def _sudo(self, parts: list[str], stdin: str | None) -> RunResult:
        node, user = self.node, self.user
        policy = user.sudo
        if user.uid == 0:  # pragma: no cover - root never calls sudo here
            return await self._sequence(shlex.join(parts), stdin, as_root=True)
        if node.requiretty:
            return RunResult(1, "", "sudo: sorry, you must have a tty to run sudo")

        non_interactive = "-n" in parts
        read_password = "-S" in parts
        rest = [p for p in parts if p not in ("-n", "-S", "-p", "")]
        if parts and "-p" in parts:
            index = parts.index("-p")
            if index + 1 < len(parts):
                rest = [p for p in rest if p != parts[index + 1]]

        if rest[:1] == ["-l"]:
            return self._sudo_list()

        command = shlex.join(rest)
        if policy.mode == "none":
            return RunResult(
                1,
                "",
                f"{user.name} is not in the sudoers file. This incident will be reported.",
            )
        free = policy.mode == "nopasswd" or (
            policy.mode == "scoped" and _covered(command, policy.commands)
        )
        if free:
            return await self._sequence(command, stdin, as_root=True)
        if non_interactive and not read_password:
            return RunResult(1, "", "sudo: a password is required")
        if not read_password:  # pragma: no cover - installer always uses -S
            return RunResult(1, "", "sudo: a password is required")

        node.sudo_prompts += 1
        offered = (stdin or "").split("\n")[0]
        if not offered or offered != (user.sudo_password or ""):
            return RunResult(
                1, "", "Sorry, try again.\nsudo: 1 incorrect password attempt"
            )
        # What follows the password line is the command's own stdin, which is
        # how ``sudo -S tee <file>`` is fed.
        remainder = (stdin or "").partition("\n")[2]
        return await self._sequence(command, remainder or None, as_root=True)

    def _sudo_list(self) -> RunResult:
        return sudo_listing(self.node, self.user)

    # ── Verbs ────────────────────────────────────────────────────────────

    async def _cmd_id(self, parts, stdin, as_root) -> RunResult:
        user = self.user
        flag = parts[1] if len(parts) > 1 else "-u"
        if flag == "-u":
            return RunResult(0, f"{user.uid}\n", "")
        if flag == "-un":
            return RunResult(0, f"{user.name}\n", "")
        if flag == "-gn":
            return RunResult(0, f"{user.name}\n", "")
        if flag == "-G":
            return RunResult(0, f"{user.uid}\n", "")
        if flag == "-nG":
            return RunResult(0, " ".join(user.groups) + "\n", "")
        return RunResult(0, f"uid={user.uid}({user.name})\n", "")

    async def _cmd_uname(self, parts, stdin, as_root) -> RunResult:
        if parts[1:] == ["-m"]:
            return RunResult(0, self.node.machine + "\n", "")
        return RunResult(0, self.node.system + "\n", "")

    async def _cmd_hostname(self, parts, stdin, as_root) -> RunResult:
        return RunResult(0, self.node.hostname + "\n", "")

    async def _cmd_true(self, parts, stdin, as_root) -> RunResult:
        return RunResult(0, "", "")

    async def _cmd_printf(self, parts, stdin, as_root) -> RunResult:
        values = [self.node.expand(value, self.user.name) for value in parts[2:]]
        return RunResult(0, "\n".join(values) + ("\n" if values else ""), "")

    async def _cmd_echo(self, parts, stdin, as_root) -> RunResult:
        values = [self.node.expand(value, self.user.name) for value in parts[1:]]
        return RunResult(0, " ".join(values) + "\n", "")

    async def _cmd_command(self, parts, stdin, as_root) -> RunResult:
        target = parts[-1]
        if target == "python3":
            return RunResult(0, self.node.python_path + "\n", "")
        return RunResult(1, "", "")

    async def _cmd_python3(self, parts, stdin, as_root) -> RunResult:
        if "-V" in parts or "--version" in parts:
            return RunResult(0, self.node.python_version + "\n", "")
        if "-c" in parts:
            script = parts[parts.index("-c") + 1]
            if "create_connection" in script:
                if self.node.can_reach_control_plane:
                    return RunResult(0, "", "")
                return RunResult(
                    1, "", "ConnectionRefusedError: [Errno 111] Connection refused"
                )
        return RunResult(0, "", "")

    async def _cmd_date(self, parts, stdin, as_root) -> RunResult:
        import time as _time

        return RunResult(0, f"{int(_time.time() + self.node.clock_skew)}\n", "")

    async def _cmd_df(self, parts, stdin, as_root) -> RunResult:
        target = parts[-1]
        blocks = self.node.free_bytes // 1024
        return RunResult(
            0,
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"/dev/nvme0n1p2 {blocks * 2} {blocks} {blocks} 50% {target}\n",
            "",
        )

    async def _cmd_stat(self, parts, stdin, as_root) -> RunResult:
        """``stat [-L] [-c FORMAT] [--] PATH...``: ``%a`` and ``%u`` only; the
        owner is root unless a root ``install -o`` handed the path to somebody."""
        node = self.node
        fmt = ""
        targets: list[str] = []
        args = iter(parts[1:])
        for token in args:
            if token == ("-f" if node.system == "Darwin" else "-c"):
                fmt = next(args, "")
            elif not token.startswith("-"):
                targets.append(token)
        lines: list[str] = []
        missing = ""
        for target in targets or [parts[-1]]:
            path = node.path(target, self.user.name)
            if not path.exists():
                missing = f"stat: cannot statx '{target}'"
                continue
            mode = f"{path.stat().st_mode & 0o7777:o}"
            owner = node.owners.get(node.expand(target, self.user.name), "root")
            uid = node.users[owner].uid if owner in node.users else 0
            if "%u" in fmt or "%a" in fmt:
                text = fmt.replace("%a", mode).replace("%u", str(uid))
                text = text.replace("%g", str(uid)).replace("%n", target)
                lines.append(text + "\n")
            else:
                lines.append(f"{path.stat().st_mode & 0o777:o}\n")
        return RunResult(1 if missing else 0, "".join(lines), missing)

    async def _cmd_mktemp(self, parts, stdin, as_root) -> RunResult:
        """``mktemp -d TEMPLATE``: a fresh 0700 directory, refused to non-root
        where the template's parent is not theirs."""
        node, user = self.node, self.user
        template = parts[-1]
        expanded = node.expand(template, user.name)
        if not _may_write(node, user, expanded, as_root):
            return RunResult(
                1,
                "",
                f"mktemp: failed to create directory via template '{template}': Permission denied",
            )
        node.temp_counter = getattr(node, "temp_counter", 0) + 1
        made = template.replace("XXXXXX", f"t{node.temp_counter:05d}")
        path = node.path(made, user.name)
        path.mkdir(parents=True, exist_ok=False)
        path.chmod(0o700)
        return RunResult(0, made + "\n", "")

    async def _cmd_sha256sum(self, parts, stdin, as_root) -> RunResult:
        import hashlib

        out: list[str] = []
        for target in parts[1:]:
            if target.startswith("-"):
                continue
            path = self.node.path(target, self.user.name)
            if not path.is_file():
                return RunResult(1, "".join(out), f"sha256sum: {target}: No such file")
            out.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {target}\n")
        return RunResult(0, "".join(out), "")

    async def _cmd_readlink(self, parts, stdin, as_root) -> RunResult:
        path = self.node.path(parts[-1], self.user.name)
        if not path.is_symlink():
            return RunResult(1, "", "")
        return RunResult(0, os.readlink(path) + "\n", "")

    async def _cmd_spark_pulse_helper(self, parts, stdin, as_root) -> RunResult:
        """Running the helper at all is what the install must never do."""
        self.node.helper_executions += 1
        return RunResult(2, "", "spark-pulse-helper: not runnable here")

    async def _cmd_ls(self, parts, stdin, as_root) -> RunResult:
        names: list[str] = []
        for target in (p for p in parts[1:] if not p.startswith("-")):
            path = self.node.path(target, self.user.name)
            if not path.is_dir():
                return RunResult(2, "", f"ls: cannot access '{target}'")
            names += sorted(child.name for child in path.iterdir())
        return RunResult(0, "".join(f"{n}\n" for n in names), "")

    async def _cmd_docker(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        if not node.docker_running:
            return RunResult(
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                "Is the docker daemon running?",
            )
        if not as_root and user.name not in node.docker_socket_users:
            return RunResult(
                1,
                "",
                "permission denied while trying to connect to the Docker daemon "
                "socket at unix:///var/run/docker.sock",
            )
        return RunResult(0, node.docker_version + "\n", "")

    async def _cmd_journalctl(self, parts, stdin, as_root) -> RunResult:
        """Only ``-u docker`` is simulated — the one unit the doctor reads."""
        node = self.node
        args = parts[1:]
        unit = args[args.index("-u") + 1] if "-u" in args else ""
        if unit != "docker":
            return RunResult(0, "-- No entries --\n", "")
        # Reading the system journal needs `systemd-journal` or `adm`
        # membership; a node where the login user has neither refuses it —
        # the doctor has to degrade gracefully rather than treat it as broken.
        if node.docker_journal_denied and not as_root:
            return RunResult(
                1, "", "No journal files were opened due to insufficient permissions."
            )
        if node.docker_running:
            return RunResult(0, "-- No entries --\n", "")
        tail = node.docker_journal_tail or (
            'dockerd[987]: time="…" level=error msg="failed to start daemon: '
            'error initializing graphdriver: driver not supported"'
        )
        return RunResult(0, tail.rstrip("\n") + "\n", "")

    async def _cmd_loginctl(self, parts, stdin, as_root) -> RunResult:
        node = self.node
        if not node.loginctl:
            return RunResult(127, "", "loginctl: command not found")
        if len(parts) > 1 and parts[1] == "show-user":
            target = parts[2] if len(parts) > 2 else self.user.name
            state = "yes" if node.linger.get(target) else "no"
            return RunResult(0, f"Linger={state}\n", "")
        if len(parts) > 1 and parts[1] == "enable-linger":
            target = parts[2] if len(parts) > 2 else self.user.name
            if not as_root and not node.linger.get(target):
                # Changing it needs root here; asking for what is already so
                # (the agent's installer always asks) changes nothing.
                return RunResult(1, "", "Failed to enable linger: Access denied")
            if not node.linger_settable and not node.linger.get(target):
                return RunResult(
                    1, "", "Failed to enable linger: Read-only file system"
                )
            node.linger[parts[2] if len(parts) > 2 else self.user.name] = True
            return RunResult(0, "", "")
        return RunResult(1, "", f"loginctl: unsupported: {shlex.join(parts)}")

    async def _cmd_usermod(self, parts, stdin, as_root) -> RunResult:
        node = self.node
        if not as_root:
            return RunResult(1, "", "usermod: Permission denied.")
        target = parts[-1]
        account = node.users.get(target)
        if account is None:
            return RunResult(6, "", f"usermod: user '{target}' does not exist")
        if "docker" not in account.groups:
            account.groups = account.groups + ("docker",)
        # Deliberately *not* adding them to docker_socket_users: a group added
        # now is not in this login's credentials, which is exactly the trap the
        # installer reports as a concession rather than assuming away.
        return RunResult(0, "", "")

    async def _cmd_mkdir(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        mode = 0o755
        targets: list[str] = []
        index = 1
        while index < len(parts):
            token = parts[index]
            if token == "-m":
                index += 1
                mode = int(parts[index], 8)
            elif token.startswith("-"):
                pass
            else:
                targets.append(token)
            index += 1
        for target in targets:
            expanded = node.expand(target, user.name)
            if not _may_write(node, user, expanded, as_root):
                return RunResult(
                    1, "", f"mkdir: cannot create '{target}': Permission denied"
                )
            path = node.path(target, user.name)
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(mode)
        return RunResult(0, "", "")

    async def _cmd_touch(self, parts, stdin, as_root) -> RunResult:
        for target in parts[1:]:
            path = self.node.path(target, self.user.name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return RunResult(0, "", "")

    async def _cmd_chmod(self, parts, stdin, as_root) -> RunResult:
        mode = int(parts[1], 8)
        for target in parts[2:]:
            path = self.node.path(target, self.user.name)
            if path.exists():
                path.chmod(mode)
        return RunResult(0, "", "")

    async def _cmd_find(self, parts, stdin, as_root) -> RunResult:
        """Only ``find <dir> -xdev ! -user <login user>``: whose files are these.

        This node's filesystem is a real temporary directory owned by whoever
        runs the tests, so ownership cannot be read off it — it is modelled by
        :attr:`SimulatedNode.foreign_owned` and answered from there. One line
        per entry, the way find prints them, so a caller that pipes into
        ``head``/``wc`` gets what it would get on a node.
        """
        node, user = self.node, self.user
        if "-user" not in parts or "!" not in parts:
            return RunResult(2, "", f"find: unsupported invocation: {parts}")
        owner = parts[parts.index("-user") + 1]
        if owner != user.name:
            return RunResult(2, "", f"find: only '! -user {user.name}' is simulated")
        targets: list[str] = []
        for token in parts[1:]:
            if token.startswith("-") or token == "!":
                break
            targets.append(token)
        lines: list[str] = []
        for target in targets:
            if not node.path(target, user.name).is_dir():
                return RunResult(1, "", f"find: '{target}': No such file or directory")
            expanded = node.expand(target, user.name)
            count = _foreign_under(node, user.name, target)
            lines.extend(f"{expanded}/entry-{index}" for index in range(count))
        return RunResult(0, "".join(line + "\n" for line in lines), "")

    async def _cmd_head(self, parts, stdin, as_root) -> RunResult:
        """``head -n N`` over its stdin — the bound on the ownership walk."""
        count = 10
        if "-n" in parts:
            count = int(parts[parts.index("-n") + 1])
        return RunResult(0, "".join((stdin or "").splitlines(True)[:count]), "")

    async def _cmd_wc(self, parts, stdin, as_root) -> RunResult:
        """``wc -l`` over its stdin."""
        if "-l" not in parts:
            return RunResult(1, "", "wc: only -l is simulated")
        return RunResult(0, f"{len((stdin or '').splitlines())}\n", "")

    async def _cmd_chown(self, parts, stdin, as_root) -> RunResult:
        """``chown -R owner[:group] <dirs>`` — the doctor's cache repair.

        Root only, as on a node, and it clears whatever :attr:`foreign_owned`
        recorded beneath each directory — which is what makes the re-diagnosis
        that follows a verification rather than an assertion.
        """
        node, user = self.node, self.user
        if not as_root:
            return RunResult(
                1, "", "chown: changing ownership: Operation not permitted"
            )
        args = [p for p in parts[1:] if not p.startswith("-")]
        if len(args) < 2:
            return RunResult(1, "", "chown: missing operand")
        if args[0].split(":")[0] not in node.users:
            return RunResult(1, "", f"chown: invalid user: '{args[0]}'")
        for target in args[1:]:
            if not node.path(target, user.name).exists():
                return RunResult(
                    1, "", f"chown: cannot access '{target}': No such file or directory"
                )
            for recorded in _foreign_keys_under(node, user.name, target):
                del node.foreign_owned[recorded]
        return RunResult(0, "", "")

    async def _cmd_cat(self, parts, stdin, as_root) -> RunResult:
        out: list[str] = []
        for target in parts[1:]:
            path = self.node.path(target, self.user.name)
            if not path.exists():
                return RunResult(1, "", f"cat: {target}: No such file or directory")
            out.append(path.read_text())
        return RunResult(0, "".join(out), "")

    async def _cmd_grep(self, parts, stdin, as_root) -> RunResult:
        """``grep -qxF -f needles hay`` (the installer's), and a pattern over
        stdin with ``-c``, ``-i``, ``-q`` and ``-E``, which is how a check
        counts lines of a read (``journalctl -k | grep -c Xid``)."""
        if "-f" not in parts:
            flags = "".join(p[1:] for p in parts[1:] if p.startswith("-"))
            words = [p for p in parts[1:] if not p.startswith("-")]
            if stdin is None or len(words) != 1 or set(flags) - set("ciqE"):
                return RunResult(2, "", "grep: unsupported invocation")
            try:
                rx = re.compile(words[0], re.IGNORECASE if "i" in flags else 0)
            except re.error:
                return RunResult(2, "", "grep: invalid pattern")
            hits = [ln for ln in stdin.splitlines() if rx.search(ln)]
            if "c" in flags:
                return RunResult(0 if hits else 1, f"{len(hits)}\n", "")
            out = "" if "q" in flags else "".join(f"{ln}\n" for ln in hits)
            return RunResult(0 if hits else 1, out, "")
        needles_path = parts[parts.index("-f") + 1]
        hay_path = parts[-1]
        needles = self.node.path(needles_path, self.user.name)
        hay = self.node.path(hay_path, self.user.name)
        if not needles.exists() or not hay.exists():
            return RunResult(2, "", "grep: No such file or directory")
        wanted = {
            line.strip() for line in needles.read_text().splitlines() if line.strip()
        }
        present = {line.strip() for line in hay.read_text().splitlines()}
        return RunResult(0 if wanted & present else 1, "", "")

    async def _cmd_test(self, parts, stdin, as_root) -> RunResult:
        flag = parts[1] if len(parts) > 2 else "-e"
        target = parts[-1]
        path = self.node.path(target, self.user.name)
        exists = path.exists() or path.is_symlink()
        if flag == "-d":
            exists = path.is_dir()
        if flag == "-f":
            exists = path.is_file()
        if flag == "-w":
            expanded = self.node.expand(target, self.user.name)
            exists = exists and (
                self.node.owners.get(expanded) == self.user.name
                or _may_write(self.node, self.user, expanded, as_root)
            )
        return RunResult(0 if exists else 1, "", "")

    async def _cmd_rm(self, parts, stdin, as_root) -> RunResult:
        import shutil

        node, user = self.node, self.user
        for target in parts[1:]:
            if target.startswith("-"):
                continue
            expanded = node.expand(target, user.name)
            if not _may_write(node, user, expanded, as_root):
                return RunResult(
                    1, "", f"rm: cannot remove '{target}': Permission denied"
                )
            path = node.path(target, user.name)
            if path.is_symlink() or path.is_file():
                path.unlink(missing_ok=True)
            elif path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
        return RunResult(0, "", "")

    async def _cmd_shred(self, parts, stdin, as_root) -> RunResult:
        for target in parts[1:]:
            if target.startswith("-"):
                continue
            self.node.path(target, self.user.name).unlink(missing_ok=True)
        return RunResult(0, "", "")

    async def _cmd_mv(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        args = [p for p in parts[1:] if not p.startswith("-")]
        if len(args) != 2:
            return RunResult(1, "", "mv: unsupported invocation")
        source, destination = args
        src_path = node.path(source, user.name)
        if not (src_path.exists() or src_path.is_symlink()):
            return RunResult(
                1, "", f"mv: cannot stat '{source}': No such file or directory"
            )
        if not _may_write(
            node, user, node.expand(destination, user.name), as_root
        ) or not _may_write(node, user, node.expand(source, user.name), as_root):
            return RunResult(
                1,
                "",
                f"mv: cannot move '{source}' to '{destination}': Permission denied",
            )
        dst_path = node.path(destination, user.name)
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.rename(dst_path)
        return RunResult(0, "", "")

    async def _cmd_cp(self, parts, stdin, as_root) -> RunResult:
        """``cp [-p] [--] SRC DST`` for one file: bytes and mode copied."""
        node, user = self.node, self.user
        args = [p for p in parts[1:] if not p.startswith("-")]
        if len(args) != 2:
            return RunResult(1, "", "cp: unsupported invocation")
        source, destination = args
        src = node.path(source, user.name)
        if not src.is_file():
            return RunResult(1, "", f"cp: cannot stat '{source}'")
        if not _may_write(node, user, node.expand(destination, user.name), as_root):
            return RunResult(
                1, "", f"cp: cannot create '{destination}': Permission denied"
            )
        dst = node.path(destination, user.name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
        dst.chmod(src.stat().st_mode & 0o7777)
        return RunResult(0, "", "")

    async def _cmd_ln(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        args = [p for p in parts[1:] if not p.startswith("-")]
        if len(args) != 2:
            return RunResult(1, "", "ln: unsupported invocation")
        target, link = args
        expanded = node.expand(link, user.name)
        if not _may_write(node, user, expanded, as_root):
            return RunResult(1, "", f"ln: {link}: Permission denied")
        path = node.path(link, user.name)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        os.symlink(target, path)
        return RunResult(0, "", "")

    async def _cmd_tar(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        archive = parts[parts.index("-xzf") + 1] if "-xzf" in parts else ""
        destination = parts[parts.index("-C") + 1] if "-C" in parts else "."
        source = node.path(archive, user.name)
        if not source.exists():
            return RunResult(2, "", f"tar: {archive}: No such file or directory")
        out = node.path(destination, user.name)
        if not _may_write(node, user, node.expand(destination, user.name), as_root):
            return RunResult(2, "", f"tar: {destination}: Permission denied")
        out.mkdir(parents=True, exist_ok=True)
        with tarfile.open(source, "r:gz") as tar:
            for member in tar.getmembers():
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                target = out / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(extracted.read())
                target.chmod(member.mode)
        return RunResult(0, "", "")

    async def _cmd_install(self, parts, stdin, as_root) -> RunResult:
        node, user = self.node, self.user
        mode = 0o755
        positional: list[str] = []
        directories = False
        owner = ""
        index = 1
        while index < len(parts):
            token = parts[index]
            if token == "-m":
                index += 1
                mode = int(parts[index], 8)
            elif token == "-o":
                index += 1
                owner = parts[index]
            elif token == "-g":
                index += 1
            elif token == "-d":
                directories = True
            elif token.startswith("-"):
                pass
            else:
                positional.append(token)
            index += 1
        if directories:
            for target in positional:
                expanded = node.expand(target, user.name)
                if not _may_write(node, user, expanded, as_root):
                    return RunResult(
                        1,
                        "",
                        f"install: cannot create directory '{target}': Permission denied",
                    )
                made = node.path(target, user.name)
                made.mkdir(parents=True, exist_ok=True)
                made.chmod(mode)
                if owner and owner != "root":
                    node.owners[expanded] = owner
                elif owner == "root":  # install -d -o root repairs a handed-over one
                    node.owners.pop(expanded, None)
            return RunResult(0, "", "")
        if len(positional) != 2:
            return RunResult(1, "", "install: unsupported invocation")
        source, destination = positional
        if not _may_write(node, user, node.expand(destination, user.name), as_root):
            return RunResult(
                1, "", f"install: cannot create '{destination}': Permission denied"
            )
        src = node.path(source, user.name)
        dst = node.path(destination, user.name)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes() if src.exists() else b"")
        dst.chmod(mode)
        return RunResult(0, "", "")

    # ── The fabric: netplan, nmcli, ip, ping ─────────────────────────────

    async def _cmd_netplan(self, parts, stdin, as_root) -> RunResult:
        """``netplan generate`` parses the file; ``netplan apply`` enacts it.

        The parser is the few lines the planner writes, read back: an
        ``ethernets:`` block whose entries carry ``addresses: [cidr]`` and
        ``mtu: n``. Anything else the file says is ignored, which is what makes
        this a simulator and not a second netplan.
        """
        node = self.node
        if not as_root:
            return RunResult(1, "", "netplan: Permission denied (are you root?)")
        verb = parts[1] if len(parts) > 1 else ""
        if verb not in ("generate", "apply"):
            return RunResult(2, "", f"netplan: unknown command {verb!r}")
        if node.netplan_error:
            return RunResult(1, "", node.netplan_error)
        if verb == "apply":
            for cidr_by_dev, mtu_by_dev in [_parse_netplan_dir(node)]:
                node.addresses.update(cidr_by_dev)
                node.mtus.update(mtu_by_dev)
                for dev, mtu in mtu_by_dev.items():
                    sysfs = node.path(f"/sys/class/net/{dev}/mtu", "root")
                    sysfs.parent.mkdir(parents=True, exist_ok=True)
                    sysfs.write_text(f"{mtu}\n")
        return RunResult(0, "", "")

    async def _cmd_nmcli(self, parts, stdin, as_root) -> RunResult:
        node = self.node
        if node.nm_profiles is None:
            return RunResult(127, "", "nmcli: command not found")
        args = [a for a in parts[1:] if a not in ("-t",)]
        if args[:1] == ["-f"]:
            args = args[2:]
        if args[:2] == ["connection", "show"]:
            lines = [f"{name}:{p['device']}" for name, p in node.nm_profiles.items()]
            return RunResult(0, "\n".join(lines) + ("\n" if lines else ""), "")
        if not as_root:
            return RunResult(4, "", "Error: Insufficient privileges.")
        if args[:2] == ["connection", "modify"] and len(args) >= 5:
            profile = node.nm_profiles.get(args[2])
            if profile is None:
                return RunResult(10, "", f"Error: unknown connection '{args[2]}'.")
            if args[3] == "connection.autoconnect":
                profile["autoconnect"] = args[4] == "yes"
            return RunResult(0, "", "")
        if args[:2] == ["connection", "down"] and len(args) >= 3:
            profile = node.nm_profiles.get(args[2])
            if profile is None:
                return RunResult(10, "", f"Error: unknown connection '{args[2]}'.")
            profile["active"] = False
            return RunResult(0, "", "")
        return RunResult(2, "", "nmcli: unsupported invocation")

    async def _cmd_ip(self, parts, stdin, as_root) -> RunResult:
        """Only ``ip -o -f inet addr show dev X``, as the read-back asks it."""
        if "dev" not in parts:
            return RunResult(1, "", "ip: unsupported invocation")
        dev = parts[parts.index("dev") + 1]
        cidr = self.node.addresses.get(dev)
        if not cidr:
            return RunResult(0, "", "")
        return RunResult(
            0, f"2: {dev}    inet {cidr} brd 0.0.0.0 scope global {dev}\n", ""
        )

    async def _cmd_ping(self, parts, stdin, as_root) -> RunResult:
        target = parts[-1]
        if target in self.node.fabric_peers:
            return RunResult(
                0, "2 packets transmitted, 2 received, 0% packet loss\n", ""
            )
        return RunResult(1, "", f"From {target}: Destination Host Unreachable")

    async def _cmd_visudo(self, parts, stdin, as_root) -> RunResult:
        target = parts[-1]
        path = self.node.path(target, self.user.name)
        if not path.exists():
            return RunResult(1, "", f"visudo: {target}: No such file or directory")
        text = path.read_text()
        if "NOPASSWD" not in text and "ALL" not in text:
            return RunResult(1, "", f"visudo: {target}: parse error")
        return RunResult(0, f"{target}: parsed OK\n", "")

    async def _cmd_systemctl(self, parts, stdin, as_root) -> RunResult:
        node = self.node
        scope = "user" if "--user" in parts else "system"
        args = [p for p in parts[1:] if not p.startswith("--")]
        if scope == "user" and not node.user_manager:
            return RunResult(1, "", "Failed to connect to bus: No medium found")
        if scope == "system" and not node.system_manager:
            return RunResult(1, "", "Failed to connect to bus: Host is down")
        if scope == "system":
            answered = self._os_unit_verb(parts[1:], as_root)
            if answered is not None:
                return answered
        verb = args[0] if args else ""
        unit_name = args[1] if len(args) > 1 else ""

        # `user@<uid>.service` is a system template unit present on every
        # systemd host; restarting it rebuilds the login user's manager. It
        # is not a file the installer wrote, so model it as always there.
        if unit_name.startswith("user@") and verb in ("enable", "start", "restart"):
            node.user_manager_restarts += 1
            return RunResult(0, "", "")

        # `docker.service` is the OS's own unit too, not one the installer
        # wrote — restarting it is exactly the doctor's buildkit repair, and
        # simulating it as always recovering docker is what makes that repair
        # verifiable rather than a call into a unit file that never existed.
        if unit_name == "docker" and verb in ("enable", "start", "restart"):
            node.docker_running = True
            return RunResult(0, "", "")

        if verb == "is-system-running":
            return RunResult(1, "degraded\n", "")
        if verb == "daemon-reload":
            return RunResult(0, "", "")
        if verb in ("enable", "start", "restart") and len(args) > 2:
            for name in args[1:]:
                done = await self._start_unit(
                    name, scope, as_root, restart=verb == "restart"
                )
                if not done.ok:
                    return done
            return RunResult(0, "", "")
        if verb == "try-restart":
            for name in args[1:]:
                held = node.units.get(name)
                if held is not None and held.active:
                    held.enabled = True
            return RunResult(0, "", "")
        if verb in ("enable", "start", "restart"):
            return await self._start_unit(
                unit_name, scope, as_root, restart=verb == "restart"
            )
        if verb in ("disable", "stop"):
            for name in args[1:] or [unit_name]:
                unit = node.units.get(name)
                if unit is not None:
                    await _stop_unit(unit)
                    unit.active = False
                    if verb == "disable":
                        unit.enabled = False
            return RunResult(0, "", "")
        if verb == "is-active":
            # `docker.service` is the OS's own unit, not one the installer
            # wrote, so it is not tracked in `node.units` — its state mirrors
            # `docker_running` directly, the same fact `_cmd_docker` answers.
            if unit_name == "docker":
                return RunResult(
                    0 if node.docker_running else 3,
                    ("active" if node.docker_running else "failed") + "\n",
                    "",
                )
            unit = node.units.get(unit_name)
            active = bool(unit and unit.active)
            return RunResult(
                0 if active else 3, ("active" if active else "inactive") + "\n", ""
            )
        if verb == "is-enabled":
            unit = node.units.get(unit_name)
            enabled = bool(unit and unit.enabled)
            return RunResult(
                0 if enabled else 1, ("enabled" if enabled else "disabled") + "\n", ""
            )
        if verb in ("status", "show"):
            unit = node.units.get(unit_name)
            state = "active (running)" if unit and unit.active else "inactive (dead)"
            return RunResult(
                0 if unit and unit.active else 3,
                f"● {unit_name}\n   Active: {state}\n",
                "",
            )
        return RunResult(1, "", f"systemctl: unsupported: {shlex.join(parts)}")

    def _os_unit_verb(self, argv: list[str], as_root: bool) -> RunResult | None:
        """The units DGX OS ships and the default target: what the doctor's
        node clean-ups read and change. ``None`` means "not one of these", and
        the agent's own units fall through to the ordinary handling.

        Reading is open to any user, as ``systemctl show`` is. Changing needs
        root: an unprivileged ``disable`` on a real node is refused with
        "Interactive authentication required", which is also what makes the
        doctor's sudo path a thing a test can break.
        """
        node = self.node
        properties: list[str] = []
        rest: list[str] = []
        tokens = iter(argv)
        for token in tokens:
            if token == "-p":
                properties.append(next(tokens, ""))
            elif not token.startswith("-"):
                rest.append(token)
        verb = rest[0] if rest else ""
        names = rest[1:]

        if verb == "get-default":
            return RunResult(0, node.default_target + "\n", "")
        if verb == "show" and properties:
            return RunResult(0, _show_text(node, names, properties), "")
        if verb in ("is-active", "is-enabled") and names[:1]:
            unit = node.system_units.get(names[0])
            if unit is None:
                return None
            on = unit.active if verb == "is-active" else unit.enabled
            word = (
                ("active" if on else "inactive")
                if verb == "is-active"
                else ("enabled" if on else "disabled")
            )
            return RunResult(0 if on else 3, word + "\n", "")
        if verb not in ("set-default", "enable", "disable", "stop", "start"):
            return None
        if verb != "set-default" and not (names and names[0] in node.system_units):
            return None
        if not as_root:
            return RunResult(
                1, "", "Failed to {}: Interactive authentication required.".format(verb)
            )
        if verb == "set-default":
            node.default_target = names[0] if names else node.default_target
            return RunResult(0, "", "")
        unit = node.system_units[names[0]]
        now = "--now" in argv
        if verb == "disable":
            unit.enabled = False
            unit.active = unit.active and not now
        elif verb == "enable":
            unit.enabled = True
            unit.active = unit.active or now
            if names[0] == "nvidia-persistenced.service" and unit.active:
                # The daemon turns persistence mode on; a GPU that does not
                # report it (a GB10's N/A) still does not.
                if node.signals.persistence is not None and (
                    node.signals.daemon_sets_persistence
                ):
                    node.signals.persistence = True
        elif verb == "stop":
            unit.active = False
        elif verb == "start":
            unit.active = True
        return RunResult(0, "", "")

    async def _cmd_snap(self, parts, stdin, as_root) -> RunResult:
        if self.node.snaps is None:
            return RunResult(127, "", "snap: command not found")
        return RunResult(0, _snap_text(self.node), "")

    async def _cmd_sysctl(self, parts, stdin, as_root) -> RunResult:
        """``sysctl -w key=value``, for the settings the doctor changes."""
        if not as_root:
            return RunResult(1, "", "sysctl: permission denied on key")
        if "-w" not in parts or len(parts) < 3:
            return RunResult(1, "", f"sysctl: unsupported: {shlex.join(parts)}")
        key, _, value = parts[-1].partition("=")
        known = {t.sysctl.key for t in node_tuning.TUNINGS if t.sysctl}
        if key not in known or not value.strip().isdigit():
            return RunResult(1, "", f"sysctl: cannot stat /proc/sys/{key}")
        knob = self.node.path("/proc/sys/" + key.replace(".", "/"), "root")
        knob.parent.mkdir(parents=True, exist_ok=True)
        knob.write_text(value.strip() + "\n")
        return RunResult(0, f"{key} = {value.strip()}\n", "")

    async def _cmd_tee(self, parts, stdin, as_root) -> RunResult:
        """``tee <file>``: stdin to the file and to stdout, as root or refused."""
        targets = [p for p in parts[1:] if not p.startswith("-")]
        text = stdin or ""
        for target in targets:
            expanded = self.node.expand(target, self.user.name)
            if not _may_write(self.node, self.user, expanded, as_root):
                return RunResult(1, "", f"tee: {target}: Permission denied")
            path = self.node.path(target, self.user.name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return RunResult(0, text, "")

    async def _cmd_nc(self, parts, stdin, as_root) -> RunResult:
        """``nc -z -G SECONDS HOST PORT``."""
        return RunResult(0 if self.node.can_reach_control_plane else 1, "", "")

    async def _cmd_shasum(self, parts, stdin, as_root) -> RunResult:
        """``shasum -a 256 FILE``, which prints what ``sha256sum`` does."""
        return await self._cmd_sha256sum(["sha256sum", parts[-1]], stdin, as_root)

    async def _cmd_launchctl(self, parts, stdin, as_root) -> RunResult:
        """``bootstrap``, ``bootout`` and ``print`` of the agent's own job."""
        node = self.node
        if node.system != "Darwin":
            return RunResult(127, "", "launchctl: command not found")
        label = "com.sparkpulse.agent"
        verb, held = parts[1], node.units.get(label)
        loaded = held is not None and held.enabled
        if verb == "print":
            if not loaded:
                return RunResult(113, "", f'Could not find service "{label}"')
            state = "running" if held.active else "not running"
            return RunResult(0, f"{parts[2]} = {{\n\tstate = {state}\n}}\n", "")
        if verb == "bootout":
            if not loaded:
                return RunResult(3, "", "Boot-out failed: 3: No such process")
            await _stop_unit(held)
            held.active = held.enabled = False
            return RunResult(0, "", "")
        if verb == "kickstart":
            if not loaded:
                return RunResult(113, "", f'Could not find service "{label}"')
            held.active = True
            return RunResult(0, "", "")
        if verb != "bootstrap" or loaded:
            return RunResult(5, "", "Bootstrap failed: 5: Input/output error")
        job = plistlib.loads(node.path(parts[3], self.user.name).read_bytes())
        unit = node.units.setdefault(label, UnitState(label, scope="user"))
        unit.enabled = unit.active = True
        unit.exec_start = shlex.join(job["ProgramArguments"])
        if not node.agent_dials_home:
            return RunResult(0, "", "")
        result = await self._agent(
            [
                *job["ProgramArguments"],
                "--dir",
                job["EnvironmentVariables"]["SPARK_PULSE_AGENT_DIR"],
            ],
            background=True,
        )
        if not result.ok:
            unit.active = False
        unit.task = getattr(self, "_last_task", None)
        unit.session = getattr(self, "_last_session", None)
        return RunResult(0, "", "")

    async def _start_unit(
        self, unit_name: str, scope: str, as_root: bool, *, restart: bool
    ) -> RunResult:
        node, user = self.node, self.user
        unit_dir = (
            f"{node.home(user.name)}/.config/systemd/user"
            if scope == "user"
            else "/etc/systemd/system"
        )
        unit_file = node.path(f"{unit_dir}/{unit_name}", user.name)
        if not unit_file.exists():
            return RunResult(
                1, "", f"Failed to enable unit: Unit file {unit_name} does not exist."
            )
        if unit_name.startswith(
            ("spark-pulse-helper.", "spark-pulse-actions.", "spark-pulse-caches.")
        ):
            # The helper's units are root services, not an agent that dials
            # home: track their state and run nothing (#250).
            held = node.units.setdefault(unit_name, UnitState(unit_name, scope=scope))
            held.enabled = True
            held.active = True
            return RunResult(0, "", "")
        exec_start = ""
        identity_dir = ""
        for line in unit_file.read_text().splitlines():
            if line.startswith("ExecStart="):
                exec_start = line.split("=", 1)[1].strip()
            if line.startswith("Environment=SPARK_PULSE_AGENT_DIR="):
                identity_dir = line.split("=", 2)[2].strip()
        unit = node.units.setdefault(unit_name, UnitState(unit_name, scope=scope))
        unit.enabled = True
        unit.exec_start = exec_start
        if restart or unit.active:
            await _stop_unit(unit)
        unit.active = True
        if not node.agent_dials_home:
            # The unit is "running" as far as systemd is concerned and the
            # agent never appears in the hub. The install has to notice.
            return RunResult(0, "", "")
        argv = shlex.split(exec_start)[1:]
        if identity_dir and "--dir" not in argv:
            argv += ["--dir", identity_dir]
        result = await self._agent([shlex.split(exec_start)[0], *argv], background=True)
        if not result.ok:
            unit.active = False
            return RunResult(
                1, "", f"Job for {unit_name} failed: {result.stderr[:200]}"
            )
        unit.task = getattr(self, "_last_task", None)
        unit.session = getattr(self, "_last_session", None)
        return RunResult(0, "", "")

    async def _agent(
        self, parts: list[str], *, background: bool, stdin: str | None = None
    ) -> RunResult:
        self.node._last_agent_task = None
        self.node._last_agent_session = None
        result = await self.node.agent_runner(
            self.node,
            self.user,
            parts[1:],
            background=background,
            program=parts[0],
            session=self,
            stdin=stdin,
        )
        self._last_task = self.node._last_agent_task
        self._last_session = self.node._last_agent_session
        return result


def _show_text(node: "SimulatedNode", names: list[str], properties: list[str]) -> str:
    """``systemctl show -p … <units>``: one ``key=value`` stanza per unit."""
    wanted = [p for p in properties if p]
    stanzas = []
    for name in names:
        unit = node.system_units.get(name)
        if unit is None:
            values = {
                "Id": name,
                "LoadState": "not-found",
                "ActiveState": "inactive",
                "UnitFileState": "",
                "MemoryCurrent": "[not set]",
            }
        else:
            values = {
                "Id": name,
                "LoadState": "loaded",
                "ActiveState": "active" if unit.active else "inactive",
                "UnitFileState": "enabled" if unit.enabled else "disabled",
                "MemoryCurrent": (
                    str(unit.memory_bytes)
                    if unit.active and unit.memory_bytes is not None
                    else "[not set]"
                ),
            }
        stanzas.append("\n".join(f"{k}={v}" for k, v in values.items() if k in wanted))
    return "\n\n".join(stanzas) + "\n"


def _snap_text(node: "SimulatedNode") -> str:
    rows = ["Name  Version  Rev  Tracking  Publisher  Notes"]
    rows += [
        f"{name}  1.0  1  latest/stable  canonical  -" for name in node.snaps or []
    ]
    return "\n".join(rows) + "\n"


def sudo_listing(node: "SimulatedNode", user: SimulatedUser) -> RunResult:
    """What ``sudo -n -l`` prints for ``user``: the policy, or why it cannot.

    A node whose agent runs under ``NoNewPrivileges`` (``no_new_privileges``)
    refuses to list at all, as sudo does there, whatever the policy says.
    """
    policy = user.sudo
    if node.no_new_privileges:
        return RunResult(
            1,
            "",
            'sudo: The "no new privileges" flag is set, which prevents sudo '
            "from running as root.\n"
            "sudo: If sudo is running in a container, you may need to adjust "
            "the container configuration to disable the flag.",
        )
    header = f"User {user.name} may run the following commands on {node.hostname}:\n"
    if policy.mode == "none":
        return RunResult(
            1,
            "",
            f"Sorry, user {user.name} is not allowed to run sudo on {node.hostname}.",
        )
    if policy.mode == "nopasswd":
        return RunResult(0, header + "    (ALL : ALL) NOPASSWD: ALL\n", "")
    if policy.mode == "scoped":
        return RunResult(
            0,
            header + "    (root) NOPASSWD: " + ", ".join(policy.commands) + "\n",
            "",
        )
    # A sudoer who must authenticate cannot even list without doing so.
    return RunResult(1, "", "sudo: a password is required")


def agent_stub_handler(node: "SimulatedNode", user: str) -> Any:
    """Answer what this node's own agent would, to the operations the doctor asks.

    The stub a simulated unit starts answers ``get_facts``, ``check_node`` (the
    runtime checks, judged over :func:`_check_host`) and ``diagnose`` (the
    doctor's typed reads, :mod:`spark_pulse.mock.node_diagnosis`), and refuses
    everything else, which is the right default — silence and refusal are
    different things and a stub should never be silent by accident. ``diagnose``
    is the one operation the doctor asks over the agent channel rather than over
    SSH: the control node has no SSH user, so its engine caches are counted by
    the agent itself, answered here out of the same
    :attr:`SimulatedNode.foreign_owned` model ``_cmd_find`` reads — so the two
    channels cannot disagree about what is on the node.
    """
    from spark_pulse.agent import agent_pb2 as pb

    def handler(command: Any) -> Any:
        result = pb.CommandResult(command_id=command.command_id)
        if command.WhichOneof("op") == "get_facts":
            from spark_pulse.mock.agent_node import facts

            result.facts.CopyFrom(facts())
            return result
        if command.WhichOneof("op") == "check_node":
            from spark_pulse.agent import checks as node_checks
            from spark_pulse.mock import node_checks as simulated

            request = node_checks.CheckRequest.from_pb(command.check_node)
            result.node_checks.CopyFrom(
                simulated.answer(request, _check_host(node)).to_pb()
            )
            return result
        if command.WhichOneof("op") == "diagnose":
            from spark_pulse.mock import node_diagnosis

            result.diagnosis.CopyFrom(
                node_diagnosis.answer(command.diagnose, node, user)
            )
            return result
        result.failure.CopyFrom(
            pb.CommandFailure(
                type="NotImplementedError",
                message=f"the stub was not scripted for {command.WhichOneof('op')}",
            )
        )
        return result

    return handler


def _probe_answer(node: "SimulatedNode", user: str, command: str) -> tuple[int, str]:
    """What the node would say to the probes the doctor sends its agent.

    The cache check's ``id -un`` and bounded ``find``, and the run backend's
    runtime commands (#168), which a simulated node answers as a Docker node
    with the NVIDIA toolkit — a Spark. Anything else is "command not found",
    never an exception: a handler that raises leaves the stub silent, and a
    silent agent stalls every later command on the same stream.
    """
    if command.strip() == "id -un":
        return 0, user + "\n"
    if command.startswith("getent group "):
        # The group as the node reads it, not as a unit that may hold a stale
        # copy wrote it: the members are the accounts whose groups name it.
        group = command.split()[-1]
        members = ",".join(n for n, u in node.users.items() if group in u.groups)
        return 0, f"{group}:x:998:{members}\n"
    catalogued = _catalogue_probe_answer(node, user, command)
    if catalogued is not None:
        return catalogued
    signalled = _signal_probe_answer(node, user, command)
    if signalled is not None:
        return signalled
    head = command.split("|", 1)[0].replace("2>/dev/null", "").strip()
    try:
        parts = shlex.split(head)
    except ValueError:
        return 127, ""
    tuning = _tuning_probe_answer(node, parts)
    if tuning is not None:
        return tuning
    if parts[:1] != ["find"] or "-user" not in parts:
        return 127, ""
    directory = parts[1]
    if not node.path(directory, user).is_dir():
        return 0, "0\n"
    return 0, f"{_foreign_under(node, user, directory)}\n"


def _catalogue_probe_answer(
    node: "SimulatedNode", user: str, command: str
) -> tuple[int, str] | None:
    """The doctor catalogue's host reads (``spark_pulse.agent.doctor_checks``),
    answered from the same node model the SSH commands read, so the two
    channels cannot disagree. ``None`` is "not one of these"."""
    import time as _time

    if command == "id -un":
        return 0, user + "\n"
    if command.startswith("id -nG"):
        account = node.users.get(user)
        groups = account.groups if account else ()
        if command == "id -nG" and node.agent_groups is not None:
            groups = node.agent_groups  # what the running agent was started with
        return 0, " ".join(groups) + "\n"
    parts = command.split()
    if parts[:1] == ["systemctl"] and parts[-2:-1] in (["is-active"], ["is-enabled"]):
        scope = "user" if "--user" in parts else "system"
        verb, name = parts[-2], parts[-1]
        if scope == "user" and not node.user_manager:
            return 1, ""
        if scope == "system" and not node.system_manager:
            return 1, ""
        if name == "docker" and verb == "is-active":
            return (0, "active\n") if node.docker_running else (3, "failed\n")
        unit = node.units.get(name)
        if unit is None or unit.scope != scope:
            return (3, "inactive\n") if verb == "is-active" else (1, "disabled\n")
        if verb == "is-active":
            return (0, "active\n") if unit.active else (3, "inactive\n")
        return (0, "enabled\n") if unit.enabled else (1, "disabled\n")
    if command.startswith("loginctl show-user"):
        if not node.loginctl:
            return 127, ""
        return 0, f"Linger={'yes' if node.linger.get(user) else 'no'}\n"
    if command.startswith("docker version"):
        if not node.docker_running:
            return 1, (
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                "Is the docker daemon running?\n"
            )
        if user not in node.docker_socket_users:
            return 1, (
                "permission denied while trying to connect to the Docker daemon "
                "socket at unix:///var/run/docker.sock\n"
            )
        return 0, node.docker_version + "\n"
    if command.startswith("journalctl -u docker"):
        if node.docker_journal_denied:
            return 1, "No journal files were opened due to insufficient permissions.\n"
        if node.docker_running:
            return 0, "-- No entries --\n"
        tail = node.docker_journal_tail or (
            'dockerd[987]: time="…" level=error msg="failed to start daemon: '
            'error initializing graphdriver: driver not supported"'
        )
        return 0, tail.rstrip("\n") + "\n"
    if command.startswith("df -Pk"):
        blocks = node.free_bytes // 1024
        return 0, (
            "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
            f"/dev/nvme0n1p2 {blocks * 2} {blocks} {blocks} 50% /\n"
        )
    if command == "date +%s":
        return 0, f"{int(_time.time() + node.clock_skew)}\n"
    return None


def _check_host(node: "SimulatedNode") -> Any:
    """What this simulated node's files and daemon say to a ``CheckNode``.

    The node's profile (a Spark when it has none) is the machine; its Docker
    version, data root and whether the daemon is up are the node's own, so the
    two channels cannot disagree about them.
    """
    from spark_pulse.mock import node_checks as simulated

    host = (
        simulated.host_for(node.profile)
        if node.profile is not None
        else simulated.SimHost()
    )
    host.docker_version = node.docker_version
    if node.signals.container_runtime == "podman":
        host.store_root = node.signals.docker_root
    else:
        host.docker_root = node.signals.docker_root
    if not node.docker_running:
        host.runtime = "unknown"
    return host


def _run_sync(coroutine: Any) -> Any:
    """Drive a coroutine that never awaits real I/O (the simulated shell) to its
    end from a synchronous handler."""
    try:
        coroutine.send(None)
    except StopIteration as done:
        return done.value
    coroutine.close()
    raise RuntimeError("the simulated shell suspended")


def _signal_probe_answer(
    node: "SimulatedNode", user: str, command: str
) -> tuple[int, str] | None:
    """The health reads of :mod:`spark_pulse.mock.node_signals` over the agent
    channel. The agent runs unprivileged, so a kernel journal the login user
    cannot read is refused here exactly as it is over SSH. A pipeline whose
    first stage is one of these reads runs through the same ``_piped`` the SSH
    shell uses, so the two channels agree on every later stage."""
    first = command.split("|", 1)[0].replace("2>/dev/null", "")
    try:
        parts = shlex.split(first)
    except ValueError:
        return None
    result = node_signals.answer(node, parts, privileged=False, user=user)
    if result is None:
        return None
    account = node.users.get(user)
    if "|" in command and "||" not in command and account is not None:
        session = SimulatedSession(node, account)
        piped = _run_sync(
            session._piped(command.replace("2>/dev/null", ""), None, as_root=False)
        )
        return piped.returncode, piped.stdout or piped.stderr
    code, stdout, stderr = result
    return code, stdout or stderr


def _tuning_probe_answer(
    node: "SimulatedNode", parts: list[str]
) -> tuple[int, str] | None:
    """The read-only commands behind the doctor's node clean-ups, for the
    agent channel: the same node model :meth:`SimulatedSession._os_unit_verb`
    answers from, so the two channels cannot disagree."""
    if parts[:2] == ["systemctl", "get-default"]:
        return 0, node.default_target + "\n"
    if parts[:2] == ["systemctl", "show"]:
        properties: list[str] = []
        names: list[str] = []
        tokens = iter(parts[2:])
        for token in tokens:
            if token == "-p":
                properties.append(next(tokens, ""))
            elif not token.startswith("-"):
                names.append(token)
        return 0, _show_text(node, names, properties)
    if parts[:1] == ["snap"] and parts[1:2] == ["list"]:
        if node.snaps is None:
            return 127, ""
        return 0, _snap_text(node)
    if (
        parts[:1] == ["cat"]
        and len(parts) == 2
        and parts[1].startswith(("/proc/sys/", "/proc/cmdline"))
    ):
        knob = node.path(parts[1], "root")
        if not knob.exists():
            return 1, ""
        return 0, knob.read_text()
    return None


def _foreign_keys_under(node: "SimulatedNode", user: str, directory: str) -> list[str]:
    """The ``foreign_owned`` entries that live at or under ``directory``."""
    prefix = node.expand(directory, user).rstrip("/")
    found = []
    for recorded in node.foreign_owned:
        resolved = node.expand(recorded, user).rstrip("/")
        if resolved == prefix or resolved.startswith(prefix + "/"):
            found.append(recorded)
    return found


def _foreign_under(node: "SimulatedNode", user: str, directory: str) -> int:
    """How many entries at or under ``directory`` somebody else owns."""
    return sum(
        node.foreign_owned[key] for key in _foreign_keys_under(node, user, directory)
    )


def _split_pipeline(clause: str) -> list[str]:
    """Split on top-level ``|``, keeping quoted text alone.

    ``&&`` and ``||`` are gone by the time this runs — :func:`_split_operators`
    consumed them — so every bar left is a pipe.
    """
    stages: list[str] = []
    current: list[str] = []
    quote = ""
    for char in clause:
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "'\"":
            quote = char
            current.append(char)
            continue
        if char == "|":
            stages.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    stages.append("".join(current).strip())
    return [stage for stage in stages if stage]


def _covered(command: str, allowed: tuple[str, ...]) -> bool:
    """Whether a scoped ``NOPASSWD`` list covers this command."""
    if command in allowed:
        return True
    try:
        argv0 = shlex.split(command)[0]
    except (ValueError, IndexError):  # pragma: no cover
        return False
    return argv0 in allowed


def _may_write(
    node: SimulatedNode, user: SimulatedUser, path: str, as_root: bool
) -> bool:
    """A crude but honest permission model: home and /tmp, or be root."""
    if as_root or user.uid == 0:
        return True
    home = node.home(user.name)
    return path.startswith(home + "/") or path == home or path.startswith("/tmp/")


async def _stop_unit(unit: UnitState) -> None:
    session, unit.session = unit.session, None
    if session is not None:
        try:
            await session.close()
        except Exception:  # pragma: no cover — teardown is best effort
            pass
    task = unit.task
    unit.task = None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


# ── Running the real agent, in this process ─────────────────────────────────


class SimulatedAgentRunner:
    """Answers an installer the way the agent binary would.

    The agent is a static Rust binary built for aarch64 Linux. A simulated
    node cannot execute it — the machine running these tests is usually
    neither — so what is simulated here is its *command-line contract*: the
    three things an installer invokes and what each does.

    That is a smaller claim than this class used to make, and the difference
    is worth being clear about. It used to call the Python agent's own
    ``_run``, so the refusals were the agent's real code. They are now the
    binary's, and they are tested as the binary's:
    ``tests/test_agent_rust_interop.py`` covers ``--help`` exiting zero, an
    existing identity plus a token being refused by name, a spent token, a
    substituted trust bundle and a partial identity directory — each against
    the shipped binary. What is under test *here* is the installer: the
    unpacking, the scoping, the unit file, the sudo, and that no secret ever
    reaches an argv.
    """

    #: What `--help` prints. The installer only checks the exit code, but a
    #: node that answered with nothing would make a broken verification look
    #: like a working one.
    USAGE = "Usage: spark-pulse-agent [OPTIONS] --control <HOST:PORT>\n"

    def __init__(self, docker_factory: Callable[[], Any] | None = None):
        self._docker_factory = docker_factory
        self._agents: dict[str, Any] = {}

    def agent_for(self, host: str):
        """The connected stub node for a host, if it started one."""
        return self._agents.get(host)

    async def __call__(
        self,
        node: SimulatedNode,
        user: SimulatedUser,
        argv: list[str],
        *,
        background: bool,
        program: str = "",
        session: Any = None,
        stdin: str | None = None,
    ) -> RunResult:
        if "--help" in argv or "-h" in argv:
            return RunResult(0, self.USAGE, "")
        if "--version" in argv:
            from spark_pulse.version import __version__

            return RunResult(0, f"spark-pulse-agent {__version__}\n", "")
        if argv[:1] in (["install"], ["uninstall"]) and session is not None:
            report = _SimulatedInstaller(node, user, session, program, argv[1:], stdin)
            run = report.install if argv[0] == "install" else report.uninstall
            return await run()

        if argv[:1] == ["install-helper"] and session is not None:
            return await _SimulatedHelperInstaller(node, user, session, argv[1:]).run()

        args = _parse_agent_argv(_map_paths(node, user, argv))
        if args is None:
            return RunResult(2, "", "argument error")
        if background:
            return await self._start(node, user, args)
        return RunResult(2, "", "argument error")

    async def _start(
        self, node: SimulatedNode, user: SimulatedUser, args: dict
    ) -> RunResult:
        """Running the unit: hold a session, as the agent process would."""
        from spark_pulse.agent.store import AgentIdentity
        from spark_pulse.mock import agent_node

        directory = Path(args["dir"])
        try:
            identity = AgentIdentity.load(directory)
        except RuntimeError as exc:
            return RunResult(1, "", str(exc))
        if identity is None:
            return RunResult(
                2, "", f"This node has no identity at {directory}, so it must enroll."
            )
        try:
            stub = agent_node.AgentStub(
                identity,
                args["control"],
                **(
                    {"handler": agent_stub_handler(node, user.name)}
                    if node.answers_diagnose
                    else {}
                ),
            )
            await stub.connect()
        except Exception as exc:
            return RunResult(1, "", f"the agent could not connect: {exc}")
        self._agents[node.host] = stub
        node._last_agent_session = stub
        node._last_agent_task = asyncio.create_task(
            _hold_session(stub), name=f"simulated-agent-{node.host}"
        )
        return RunResult(0, "", "")


#: Kept as the old name so nothing outside has to change at once.
InProcessAgentRunner = SimulatedAgentRunner

_INSTALL_VALUES = {
    "--scope": "scope",
    "--control": "control",
    "--name": "name",
    "--sudoers": "sudoers",
    "--enroll-target": "enroll_target",
    "--pin": "pin",
    "--token-file": "token_file",
}
#: The daemon that loads a Mac's agent at boot (``render::BOOT_JOB``).
BOOT_JOB = "/Library/LaunchDaemons/com.sparkpulse.agent.boot.plist"

_INSTALL_SWITCHES = {
    "--boot-only": "boot_only",
    "--json": "json",
    "--sudoers-only": "sudoers_only",
    "--sudo-password-stdin": "sudo_password_stdin",
    "--dry-run": "dry_run",
    "--remove-identity": "remove_identity",
    "--privileged-only": "privileged_only",
}


class _SimulatedInstaller:
    """``spark-pulse-agent install`` and ``uninstall`` as a node would run them.

    The real ones are Rust (``agent/src/install.rs``) and are tested there. What
    is simulated is their contract with the node: the same steps in the same
    order (every privileged step before the token is spent, then the release,
    the unit and the start), the sudo it runs spelled as the binary spells it
    (``sudo -n``, or ``sudo -S -p ''`` with the password on stdin), and the JSON
    it prints — so the Python installer is held to what the binary reports.
    The texts it writes are the binary's own (``render``) when this machine has
    one to ask, and a marked stand-in when it has none.
    """

    def __init__(self, node, user, session, program, argv, stdin):
        self.node, self.user, self.session = node, user, session
        self.program, self.stdin = program, stdin
        self.flags: dict[str, Any] = {name: "" for name in _INSTALL_VALUES.values()}
        self.flags.update({name: False for name in _INSTALL_SWITCHES.values()})
        index = 0
        while index < len(argv):
            item = argv[index]
            if item in _INSTALL_VALUES and index + 1 < len(argv):
                self.flags[_INSTALL_VALUES[item]] = argv[index + 1]
                index += 2
                continue
            if item in _INSTALL_SWITCHES:
                self.flags[_INSTALL_SWITCHES[item]] = True
            index += 1
        home = node.home(user.name)
        self.home = home
        self.mac = node.system == "Darwin"
        data = f"{home}/.local/share/spark-pulse"
        self.unit_path = f"{home}/.config/systemd/user/spark-pulse-agent.service"
        if self.mac:
            data = f"{home}/Library/Application Support/spark-pulse"
            self.unit_path = f"{home}/Library/LaunchAgents/com.sparkpulse.agent.plist"
        self.root = f"{data}/agent"
        self.identity_dir = f"{data}/agent-identity"
        self.state_path = f"{data}/sudoers-dropins"
        self.steps: list[dict[str, str]] = []
        self.warnings: list[dict[str, str]] = []
        self.password = (
            (stdin or "").split("\n")[0] if self.flags["sudo_password_stdin"] else None
        )

    def _warn(self, capability: str, message: str) -> None:
        self.warnings.append({"capability": capability, "message": message})

    def _result(
        self,
        ok: bool,
        error: str | None = None,
        node_id: str | None = None,
        code: int | None = None,
        **extra,
    ) -> RunResult:
        report: dict[str, Any] = {
            "ok": ok,
            "dry_run": False,
            "steps": self.steps,
            "warnings": self.warnings,
            **extra,
        }
        if node_id:
            report["node_id"] = node_id
        if error:
            report["error"] = error
        return RunResult(
            code if code is not None else (0 if ok else 1), json.dumps(report), ""
        )

    def _logged(self, command: str) -> None:
        """What the node's own shell would have seen: the installer's children
        are commands on the node like any other, and a test reads them there."""
        self.node.commands.append(
            {"user": self.user.name, "command": command, "stdin": None}
        )

    async def _sudo(self, *command: str) -> RunResult:
        if self.user.uid == 0:
            # A root login runs the command itself: there is no sudo to take.
            step = {"action": "run", "target": " ".join(command)}
            self.steps.append(step)
            self._logged(shlex.join(command))
            done = await self.session._sequence(shlex.join(command), None, as_root=True)
            step["status"] = done.returncode
            return done
        prefix = ["-S", "-p", ""] if self.password is not None else ["-n"]
        text = shlex.join(["sudo", *prefix, *command])
        step = {"action": "run", "target": " ".join(["sudo", *prefix, *command])}
        self.steps.append(step)
        self._logged(text)
        done = await self.session._sudo(
            [*prefix, *command],
            f"{self.password}\n" if self.password is not None else None,
        )
        step["status"] = done.returncode
        return done

    async def _shell(self, command: str) -> RunResult:
        step = {"action": "run", "target": command}
        self.steps.append(step)
        self._logged(command)
        done = await self.session._sequence(command, None, as_root=False)
        step["status"] = done.returncode
        return done

    def _dropin_text(self, kind: str) -> str:
        """The drop-in as the agent renders it **for this node's sudo**. Raises
        :class:`NotWritable` when that sudo cannot take it."""
        from spark_pulse.agent import agent_render

        text = agent_render.sudoers(
            kind, self.user.name, sudo_version=self.node.sudo_version
        )
        return text or (
            f"# simulated {kind} drop-in\n"
            f"{self.user.name} ALL=(root) NOPASSWD: /usr/bin/true\n"
        )

    async def _dropins(self, kinds: list[str]) -> str | None:
        """Stage, check, install each; the failure's text, or ``None``."""
        from spark_pulse.agent import agent_render

        work = "/tmp/spark-pulse-install.simulated"
        for kind in list(kinds):
            staged = self.node.path(f"{work}/sudoers-{kind}", self.user.name)
            staged.parent.mkdir(parents=True, exist_ok=True)
            try:
                staged.write_text(self._dropin_text(kind))
            except agent_render.NotWritable as exc:
                # This node's sudo cannot take it: a warning of its own kind,
                # and the others are still written, strict or not.
                kinds.remove(kind)
                self.warnings.append(
                    {
                        "capability": "sudoers-unsupported",
                        "message": str(exc),
                        "dropin": kind,
                    }
                )
                continue
            staged.chmod(0o600)
            checked = await self._sudo("visudo", "-cf", f"{work}/sudoers-{kind}")
            if not checked.ok:
                return f"the {kind} sudoers drop-in did not parse"
        for kind in kinds:
            name = f"spark-pulse-agent-{kind}"
            final = f"/etc/sudoers.d/{name}"
            held = f"/etc/sudoers.d/.{name}.new"
            put = await self._sudo(
                "install", "-m", "0440", "-o", "root", "-g", "root",
                f"{work}/sudoers-{kind}", held,
            )  # fmt: skip
            if not put.ok:
                return f"could not install {final}: {put.stderr.strip()}"
            if not (await self._sudo("visudo", "-cf", held)).ok:
                await self._sudo("rm", "-f", held)
                return (
                    f"the {kind} sudoers drop-in did not parse where it was installed"
                )
            moved = await self._sudo("mv", "-T", held, final)
            if not moved.ok:
                return f"could not move {final} into place"
        if kinds:
            state = self.node.path(self.state_path, self.user.name)
            state.parent.mkdir(parents=True, exist_ok=True)
            held_kinds = state.read_text().split() if state.exists() else []
            held_kinds += [k for k in kinds if k not in held_kinds]
            state.write_text("\n".join(held_kinds) + "\n")
            state.chmod(0o600)
            self.steps.append({"action": "write", "target": self.state_path})
        return None

    async def install(self) -> RunResult:
        from spark_pulse.agent import agent_render
        from spark_pulse.agent.store import AgentIdentity
        from spark_pulse.mock import agent_node
        from spark_pulse.version import __version__

        node, user, flags = self.node, self.user, self.flags
        kinds = [k for k in str(flags["sudoers"]).split(",") if k]
        if user.uid == 0:
            return self._result(False, "run this as the user the agent should run as")
        if flags["boot_only"]:
            return await self._start_at_boot()
        if kinds:
            if not (await self._sudo("true")).ok:
                if flags["sudoers_only"]:
                    return self._result(
                        False,
                        "the sudoers drop-ins were not written: sudo cannot be used here",
                    )
                self._warn(
                    "sudoers",
                    "sudo needs a password and there is no terminal to ask on; "
                    "skipping the sudoers drop-ins (the doctor's repairs will not "
                    "work until they are installed)",
                )
                kinds = []
        if flags["sudoers_only"]:
            failure = await self._dropins(kinds)
            return self._result(failure is None, failure)
        failure = await self._dropins(kinds)
        if failure:
            # Only the agent's own install goes on without a drop-in: the
            # privileged steps that cost a capability are warnings.
            self._warn(
                "sudoers", f"{failure}; carrying on without that sudoers drop-in"
            )

        node_id = None
        if flags["enroll_target"]:
            token_file = node.path(flags["token_file"], user.name)
            if not token_file.is_file():
                return self._result(False, "no join token: the token file is missing")
            pem = agent_node.TRUST_BUNDLES.get(flags["pin"])
            if pem is None:
                return self._result(
                    False,
                    "could not fetch the control plane's trust bundle "
                    "(no listener answers for this pin)",
                )
            self.steps.append({"action": "enrol", "target": flags["enroll_target"]})
            directory = node.path(self.identity_dir, user.name)
            try:
                identity = await agent_node.enroll_at(
                    flags["enroll_target"],
                    token_file.read_text().strip(),
                    trust_bundle_pem=pem,
                    trust_bundle_pin=flags["pin"],
                    directory=directory,
                    name=flags["name"] or node.host,
                )
            except Exception as exc:
                return self._result(
                    False,
                    f"the agent could not enrol; nothing was started: {exc}",
                )
            identity.save()
            node_id = identity.node_id
            held = AgentIdentity.load(directory)
            if held is None:  # pragma: no cover - save() just wrote it
                return self._result(False, "the identity was not written")

        binary = node.path(self.program, user.name).read_bytes()
        release = f"{__version__}-{hashlib.sha256(binary).hexdigest()[:12]}"
        target = node.path(f"{self.root}/{release}/bin/spark-pulse-agent", user.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(binary)
        target.chmod(0o755)
        self.steps.append(
            {
                "action": "write",
                "target": f"{self.root}/{release}/bin/spark-pulse-agent",
            }
        )
        await self._shell(f"ln -sfn {release} {shlex.quote(self.root)}/current")
        self.steps.append({"action": "symlink", "target": f"{self.root}/current"})

        if self.mac:
            return await self._load_job(str(flags["control"]), node_id)

        text = agent_render.unit(
            user.name, self.home, flags["control"], flags["name"]
        ) or (
            "[Unit]\nDescription=spark-pulse node agent (simulated unit)\n\n"
            "[Service]\n"
            "RestartPreventExitStatus=2\n"
            f"Environment=SPARK_PULSE_AGENT_DIR={self.identity_dir}\n"
            f"ExecStart={self.root}/current/bin/spark-pulse-agent "
            f"--control {flags['control']}\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        unit = node.path(self.unit_path, user.name)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(text)
        unit.chmod(0o644)
        self.steps.append({"action": "write", "target": self.unit_path})

        if not (await self._shell(f"loginctl enable-linger {user.name}")).ok:
            self._warn(
                "linger",
                "could not enable lingering; the agent will stop when you log out",
            )
        for verb in ("daemon-reload", "enable spark-pulse-agent.service"):
            done = await self._shell(f"systemctl --user {verb}")
            if not done.ok:
                return self._result(
                    False, f"systemctl {verb}: {done.stderr.strip()}", node_id
                )
        started = await self._shell(
            "systemctl --user restart spark-pulse-agent.service"
        )
        if not started.ok:
            return self._result(
                False,
                f"could not start spark-pulse-agent.service: {started.stderr.strip()}",
                node_id,
            )
        return self._result(True, node_id=node_id)

    async def _start_at_boot(self) -> RunResult:
        """``--boot-only``: root's one file, staged by the user."""
        node, user = self.node, self.user
        if not self.mac:
            return self._result(False, "--boot-only is for a Mac")
        if not node.path(self.unit_path, user.name).exists():
            return self._result(False, f"no agent is installed for {user.name}")
        if not (await self._sudo("true")).ok:
            return self._result(False, "starting at boot needs sudo")
        staged = f"{self.home}/boot.plist"
        node.path(staged, user.name).write_text(f"{self.root}/current load-job\n")
        placed = await self._sudo(
            *("install -m 0644 -o root -g wheel".split()), staged, BOOT_JOB
        )
        node.path(staged, user.name).unlink()
        return self._result(placed.ok, None if placed.ok else placed.stderr.strip())

    async def _load_job(self, control: str, node_id: str | None) -> RunResult:
        """The launchd half: the property list, then ``launchctl``."""
        plist = self.node.path(self.unit_path, self.user.name)
        plist.parent.mkdir(parents=True, exist_ok=True)
        launcher = f"{self.root}/current/bin/spark-pulse-agent"
        plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": "com.sparkpulse.agent",
                    "ProgramArguments": [launcher, "--control", control],
                    "EnvironmentVariables": {
                        "SPARK_PULSE_AGENT_DIR": self.identity_dir
                    },
                    "LimitLoadToSessionType": "Background",
                }
            )
        )
        self.steps.append({"action": "write", "target": self.unit_path})
        domain = f"user/{self.user.uid}"
        await self._shell(f"launchctl bootout {domain}/com.sparkpulse.agent")
        loaded = await self._shell(
            f"launchctl bootstrap {domain} {shlex.quote(self.unit_path)}"
        )
        if not loaded.ok:
            return self._result(
                False,
                f"could not start com.sparkpulse.agent: {loaded.stderr.strip()}",
                node_id,
            )
        return self._result(True, node_id=node_id)

    async def uninstall(self) -> RunResult:
        from spark_pulse.agent.store import AgentIdentity

        node, user, flags = self.node, self.user, self.flags
        system_unit = "/etc/systemd/system/spark-pulse-agent.service"
        system_root = "/opt/spark-pulse/agent"
        system = (
            node.path(system_unit, "root").exists()
            or node.path(system_root, "root").exists()
        )
        user_install = (
            node.path(self.unit_path, user.name).exists()
            or node.path(self.root, user.name).exists()
        )
        boot = self.mac and node.path(BOOT_JOB, "root").exists()
        found = user_install or system or boot
        identity_held = node.path(self.identity_dir, user.name).exists()
        try:
            held = AgentIdentity.load(node.path(self.identity_dir, user.name))
        except RuntimeError:
            held = None
        node_id = held.node_id if held is not None else None
        removed_identity = False
        state = node.path(self.state_path, user.name)
        kinds = state.read_text().split() if state.exists() else []
        # A recorded drop-in is owed a removal even with no unit left.
        owed = found or bool(kinds)

        def done(ok: bool = True, error: str | None = None, **extra) -> RunResult:
            return self._result(
                ok,
                error,
                node_id=node_id,
                found=found,
                removed_identity=removed_identity,
                **extra,
            )

        if not flags["privileged_only"]:
            if not owed and not (flags["remove_identity"] and identity_held):
                return done()
            if user_install:
                await self._shell(
                    f"launchctl bootout user/{user.uid}/com.sparkpulse.agent"
                    if self.mac
                    else "systemctl --user disable --now spark-pulse-agent.service"
                )
                for target in (self.unit_path, self.root):
                    self.steps.append({"action": "remove", "target": target})
                    await self.session._sequence(
                        f"rm -rf {shlex.quote(target)}", None, as_root=False
                    )
                if not self.mac:
                    await self._shell("systemctl --user daemon-reload")
            if flags["remove_identity"] and identity_held:
                self.steps.append({"action": "remove", "target": self.identity_dir})
                await self.session._sequence(
                    f"rm -rf {shlex.quote(self.identity_dir)}", None, as_root=False
                )
                removed_identity = True
        if boot:
            if not (await self._sudo("true")).ok:
                self._warn("boot", f"sudo needs a password; {BOOT_JOB} was left")
                return done(sudo_pending=True)
            await self._sudo("rm", "-f", BOOT_JOB)
        if self.mac or not (owed or flags["privileged_only"]):
            return done()

        # /etc/sudoers.d is root's: this account knows only what the agent
        # recorded when it wrote them, and removes only those.
        files = [f"/etc/sudoers.d/spark-pulse-agent-{kind}" for kind in kinds]
        dropins = "present" if files else "unknown"
        if not files and not system:
            return done(dropins=dropins, sudo_pending=False)
        if not (await self._sudo("true")).ok:
            self._warn(
                "sudoers",
                "sudo needs a password and there is no terminal to ask on; "
                "what needs root was left in place",
            )
            return done(dropins=dropins, sudo_pending=True)
        if files:
            await self._sudo("rm", "-f", *files)
            state.unlink()
        if system:
            sys_identity = node.path("/var/lib/spark-pulse/agent/identity.json", "root")
            if node_id is None and sys_identity.exists():
                node_id = json.loads(sys_identity.read_text()).get("node_id")
            await self._sudo(
                "systemctl", "disable", "--now", "spark-pulse-agent.service"
            )
            await self._sudo("rm", "-rf", system_unit)
            await self._sudo("rm", "-rf", system_root)
            if (
                flags["remove_identity"]
                and node.path("/var/lib/spark-pulse/agent", "root").exists()
            ):
                await self._sudo("rm", "-rf", "/var/lib/spark-pulse/agent")
                removed_identity = True
        return done(dropins=dropins, sudo_pending=False)


def _parse_agent_argv(argv: list[str]) -> dict | None:
    """The flags the installer passes, as a dict. Values only, no behaviour."""
    wanted = {
        "--control": "control",
        "--enroll-target": "enroll_target",
        "--token": "token",
        "--token-file": "token_file",
        "--trust-bundle": "trust_bundle",
        "--pin": "pin",
        "--dir": "dir",
        "--name": "name",
    }
    found: dict = {}
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in wanted:
            if index + 1 >= len(argv):
                return None
            found[wanted[item]] = argv[index + 1]
            index += 2
            continue
        index += 1
    if "dir" not in found:
        return None
    return found


async def _hold_session(stub) -> None:
    """Keep a simulated node's session open until its unit is stopped."""
    try:
        await asyncio.Event().wait()
    finally:
        # Synchronous, because this runs while the task is being cancelled and
        # a cancelled coroutine cannot reliably await.
        stub.abandon()


def _default_docker():
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    return MockDockerService(MockDockerClient())


def _map_paths(node: SimulatedNode, user: SimulatedUser, argv: list[str]) -> list[str]:
    """Rewrite the agent's path arguments into this node's temporary root."""
    mapped = list(argv)
    for flag in ("--dir", "--trust-bundle", "--token-file"):
        if flag in mapped:
            index = mapped.index(flag) + 1
            if index < len(mapped):
                mapped[index] = str(node.path(mapped[index], user.name))
    return mapped


def _split_operators(script: str) -> list[tuple[str, str]]:
    """Split on top-level ``&&``, ``||`` and ``;``, keeping which joined what."""
    clauses: list[tuple[str, str]] = []
    current: list[str] = []
    operator = ""
    index = 0
    quote = ""
    while index < len(script):
        char = script[index]
        if quote:
            current.append(char)
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            current.append(char)
            index += 1
            continue
        pair = script[index : index + 2]
        if pair in ("&&", "||"):
            clauses.append((operator, "".join(current).strip()))
            operator = pair
            current = []
            index += 2
            continue
        if char == ";":
            clauses.append((operator, "".join(current).strip()))
            operator = ";"
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    clauses.append((operator, "".join(current).strip()))
    return [(op, clause) for op, clause in clauses if clause]


def _parse_netplan_dir(node: "SimulatedNode") -> tuple[dict[str, str], dict[str, int]]:
    """Every ``ethernets:`` entry under ``/etc/netplan``: netdev → cidr, → mtu."""
    cidrs: dict[str, str] = {}
    mtus: dict[str, int] = {}
    directory = node.path("/etc/netplan", "root")
    if not directory.exists():
        return cidrs, mtus
    for file in sorted(directory.glob("*.yaml")):
        current = ""
        for raw in file.read_text().splitlines():
            line = raw.rstrip()
            if (
                line.startswith("    ")
                and not line.startswith("      ")
                and line.endswith(":")
            ):
                current = line.strip()[:-1]
            elif current and "addresses:" in line:
                inside = line.split("[", 1)[1].split("]", 1)[0]
                cidrs[current] = inside.split(",")[0].strip()
            elif current and "mtu:" in line:
                mtus[current] = int(line.split(":", 1)[1].strip())
    return cidrs, mtus


class _SimulatedHelperInstaller:
    """``spark-pulse-agent install-helper`` as a node would run it as root.

    The real one is Rust (``agent/src/helper_install.rs``) and is tested there,
    against a scratch root, with the safety check and the restore. What is
    simulated is its contract with the node: the bundle it is given, held to
    the digest it was sent with; the decision it makes (unchanged, install,
    a downgrade refused unless forced); the files it leaves, root-owned; the
    order it restarts the units in; and the JSON it prints.
    """

    SENTINEL_UID = "4294967294"
    SENTINEL_GROUP = "SPARKPULSE_AGENT_GROUP"
    SENTINEL_HOME = "/SPARKPULSE_AGENT_HOME"
    BINARY = "/usr/local/lib/spark-pulse/spark-pulse-helper"
    CONFIG = "/etc/spark-pulse/helper.toml"
    VERSION = "/etc/spark-pulse/helper.version"
    UNIT_DIR = "/etc/systemd/system"
    STAGE = "/var/lib/spark-pulse/helper-stage"
    MAC_JOB = "com.sparkpulse.helper.actions.plist"

    version = ""
    sha256 = ""

    def __init__(self, node, user, session, argv):
        self.node, self.user, self.session = node, user, session
        self.values = {"--agent-user": "", "--bundle": "", "--bundle-sha256": ""}
        self.mac = node.system == "Darwin"
        if self.mac:
            self.UNIT_DIR = "/Library/LaunchDaemons"
        self.force = "--force" in argv
        self.dry_run = "--dry-run" in argv
        for index, item in enumerate(argv):
            if item in self.values and index + 1 < len(argv):
                self.values[item] = argv[index + 1]
        self.steps: list[str] = []

    async def _root(self, why: str, *command: str) -> RunResult:
        text = shlex.join(command)
        self.node.commands.append({"user": "root", "command": text, "stdin": None})
        done = await self.session._sequence(text, None, as_root=True)
        if not done.ok:
            raise RuntimeError(f"{why}: {done.stderr.strip()}")
        self.steps.append(why)
        return done

    async def _activate(self, sockets: list[str], services: list[str]) -> None:
        await self._root("reload systemd", "systemctl", "daemon-reload")
        await self._root(
            "enable and start the helper sockets",
            "systemctl", "enable", "--now", *sockets,
        )  # fmt: skip
        await self._root(
            "stop the helper sockets and services so activation restarts them",
            "systemctl", "stop", *sockets, *services,
        )  # fmt: skip
        await self._root(
            "start the helper sockets onto what changed",
            "systemctl", "start", *sockets,
        )  # fmt: skip

    def _report(self, status: str, reason: str = "", **extra) -> RunResult:
        report = {
            "ok": status in ("installed", "unchanged", "dry_run"),
            "status": status,
            "reason": reason,
            "dry_run": self.dry_run,
            "steps": self.steps,
            "version": self.version,
            "sha256": self.sha256,
            **extra,
        }
        return RunResult(0 if report["ok"] else 1, json.dumps(report), "")

    async def run(self) -> RunResult:
        import io

        from spark_pulse.agent.helper_version import parse_version, refuses_downgrade

        node = self.node
        bundle = node.path(self.values["--bundle"], "root")
        if not bundle.is_file():
            return self._report("failed", f"opening {self.values['--bundle']}")
        data = bundle.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.values["--bundle-sha256"]:
            return self._report(
                "failed",
                "the bundle does not match the digest it was sent with; "
                "nothing was installed",
            )
        parts: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive.getmembers():
                name = member.name.removeprefix("./")
                if member.isfile() and (
                    name in ("bin/spark-pulse-helper", "BUNDLE.json")
                    or (name.startswith("helper/") and name.endswith(".in"))
                ):
                    parts[name] = archive.extractfile(member).read()
        helper = parts.get("bin/spark-pulse-helper")
        if helper is None or "BUNDLE.json" not in parts:
            return self._report(
                "failed", "the agent bundle carries no helper for this platform"
            )
        manifest = json.loads(parts["BUNDLE.json"])
        if hashlib.sha256(helper).hexdigest() != manifest.get("helper_sha256"):
            return self._report(
                "failed", "the helper does not match the digest the bundle names"
            )
        self.sha256 = manifest["helper_sha256"]
        self.version = str(manifest.get("helper_version") or "").strip()

        name = self.values["--agent-user"]
        if name not in node.users:
            return self._report("failed", f"there is no account named {name!r}")
        uid = node.users[name].uid
        group = (
            await self.session._sequence(f"id -gn {name}", None, as_root=True)
        ).stdout.strip() or name
        home = node.home(name)

        def fill(raw: bytes) -> str:
            return (
                raw.decode()
                .replace(self.SENTINEL_UID, str(uid))
                .replace(self.SENTINEL_GROUP, group)
                .replace(self.SENTINEL_HOME, home)
            )

        units = {
            n[len("helper/") : -len(".in")]: fill(raw)
            for n, raw in parts.items()
            if n.endswith((".socket.in", ".service.in"))
        }
        if self.mac:  # one job, which holds its own socket
            units = {self.MAC_JOB: f"actions, answering uid {uid}\n"}
        sockets = sorted(n for n in units if n.endswith((".socket", ".plist")))
        services = sorted(n for n in units if n.endswith(".service"))
        config = fill(parts["helper/helper.toml.in"])
        versioned_name = f"spark-pulse-helper-{self.sha256[:12]}"

        def read(path: str) -> str | None:
            target = node.path(path, "root")
            return target.read_text() if target.is_file() else None

        link_path = node.path(self.BINARY, "root")
        link = os.readlink(link_path) if link_path.is_symlink() else ""
        held = read(self.CONFIG)
        recorded = (read(self.VERSION) or "").strip()
        # A reinstall keeps an explicit `false`: only root turns the switch on.
        if held is not None:
            switch = [
                line.split("=", 1)[1].split("#")[0].strip()
                for line in held.splitlines()
                if "=" in line
                and line.split("=", 1)[0].strip() == "allow_unsigned_updates"
            ]
            if switch and switch[-1] not in ("true", "false"):
                return self._report(
                    "skipped",
                    f"{self.CONFIG} has allow_unsigned_updates = {switch[-1]!r}, "
                    "which is neither true nor false: fix it on the node, then "
                    "install again",
                    refused="invalid_switch",
                )
            if switch and switch[-1] == "false":
                config = config.replace(
                    "allow_unsigned_updates = true", "allow_unsigned_updates = false"
                )

        if not self.force and link and refuses_downgrade(recorded, self.version):
            return self._report(
                "skipped",
                f"the installed helper ({recorded}) is newer than {self.version}; "
                "`--force` replaces it",
                refused="downgrade",
            )
        if not self.force and link and not self.version and recorded:
            return self._report(
                "skipped",
                "this bundle names no helper version and the node records "
                f"{recorded}; the record is kept. `--force` replaces the helper "
                "regardless",
                refused="unversioned",
            )
        extra: dict[str, Any] = {}
        if not self.force and link:
            if not recorded:
                extra["note"] = (
                    "downgrade check skipped: no recorded version on the node"
                )
            elif parse_version(recorded) is None:
                extra["note"] = (
                    "downgrade check skipped: the recorded version "
                    f"{recorded!r} is not a version"
                )

        reasons: list[str] = []
        if self.force:
            reasons.append("--force: reinstalling with no checks of the old one")
        elif not link:
            reasons.append("the helper is not installed")
        else:
            if self.version and recorded != self.version:
                reasons.append(f"{self.VERSION} does not record {self.version}")
            if link != versioned_name:
                reasons.append(f"the installed binary is not {self.sha256[:12]}")
            if held != config:
                reasons.append("helper.toml differs (a different agent uid?)")
            reasons += [
                f"{n} differs"
                for n, text in units.items()
                if read(f"{self.UNIT_DIR}/{n}") != text
            ]
            for n in sockets:
                unit = node.units.get(n)
                if not (unit and unit.enabled and unit.active):
                    reasons.append(f"{n} is not enabled and active")
        action = "install" if reasons else "unchanged"
        if self.dry_run:
            return self._report("dry_run", action=action, reasons=reasons, **extra)
        if action == "unchanged":
            return self._report("unchanged", "already installed and healthy", **extra)

        stage = "/var/lib/spark-pulse-stage.SIMULATED"
        try:
            made = node.path(stage, "root")
            made.mkdir(parents=True, exist_ok=True)
            (made / "helper").write_bytes(helper)
            (made / "helper.toml").write_text(config)
            for unit_name, text in units.items():
                (made / unit_name).write_text(text)
            root = ("-o", "root", "-g", "wheel" if self.mac else "root")
            versioned = f"/usr/local/lib/spark-pulse/{versioned_name}"
            await self._root(
                "create the root-owned helper directories",
                "install", "-d", "-m", "0755", *root,
                "/usr/local/lib/spark-pulse", "/etc/spark-pulse",
            )  # fmt: skip
            await self._root(
                "install the helper binary",
                "install", "-m", "0755", *root, f"{stage}/helper", versioned,
            )  # fmt: skip
            await self._root(
                "stage the helper link",
                "ln", "-sfn", versioned_name, f"{self.BINARY}.new",
            )  # fmt: skip
            await self._root(
                "point the helper path at it",
                "mv", "-T", f"{self.BINARY}.new", self.BINARY,
            )  # fmt: skip
            await self._root(
                "write helper.toml",
                "install", "-m", "0644", *root, f"{stage}/helper.toml", self.CONFIG,
            )  # fmt: skip
            if self.version:
                (made / "helper.version").write_text(f"{self.version}\n")
                await self._root(
                    "record the helper version",
                    "install", "-m", "0644", *root,
                    f"{stage}/helper.version", self.VERSION,
                )  # fmt: skip
            else:
                await self._root("forget a recorded version", "rm", "-f", self.VERSION)
            for unit_name in sorted(units):
                await self._root(
                    f"write {unit_name}",
                    "install", "-m", "0644", *root,
                    f"{stage}/{unit_name}", f"{self.UNIT_DIR}/{unit_name}",
                )  # fmt: skip
            await self._root(
                "create the root-owned state directory",
                "install", "-d", "-m", "0755", *root, "/var/lib/spark-pulse",
            )  # fmt: skip
            await self._root(
                "create the agent's staging directory",
                "install", "-d", "-m", "0700", "-o", name, "-g", group, self.STAGE,
            )  # fmt: skip
            if self.mac:
                job = node.units.setdefault(self.MAC_JOB, UnitState(self.MAC_JOB))
                job.enabled = job.active = True
                self.steps.append("load the helper's job")
            else:
                await self._activate(sockets, services)
            directory = node.path("/usr/local/lib/spark-pulse", "root")
            for entry in directory.iterdir():
                if re.fullmatch(
                    r"spark-pulse-helper-[0-9a-f]{12}", entry.name
                ) and entry.name not in (versioned_name, link):
                    entry.unlink()
        except RuntimeError as exc:
            return self._report("failed", str(exc), **extra)
        finally:
            await self.session._sequence(f"rm -rf {stage}", None, as_root=True)
        return self._report("installed", **extra, reasons=reasons)
