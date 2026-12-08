"""Installing the privileged helper's two root services (#250).

The helper runs as root, so it is installed the way the agent is not: the agent
is the operator's and ``InstallBundle`` writes into a tree that operator owns,
while a root service must never execute a binary the operator's account can
replace. Everything this module puts down is therefore root-owned, and the one
thing it hands to the agent user is the staging directory the signed update
(#302) will use.

**One plan, one decision, two executors.** :func:`plan_install` is pure: from
the binary, the agent user and the version it renders every file, its digest
and every command. :func:`assess` is pure too: from the plan and the
:class:`Facts` read off a machine it decides ``unchanged`` or ``install`` (and
why), refuses a downgrade, and runs the safety check. A **peer** runs the plan
over the bootstrap SSH session through the installer's privilege runner
(:func:`install_over_session`); the **control node** is never reached over SSH,
so ``spark-pulse install-helper`` reads the same facts locally, makes the same
decision and either says what it would do and the one command to run
(:func:`apply_command`) or, with ``--apply``, does it (:func:`apply_locally`).
There is no script to paste: every check lives in this one code path.

**Root stages what root installs.** Files arrive in the operator's own
directory, where the operator could swap one between upload and install. So
root creates a fresh 0700 root:root directory, copies the files into it,
verifies their sha256 *there* against the digests the control plane computed,
and installs only from that directory. **Check before enabling**: the units are
written, then :func:`unsafe_paths` is asked whether anything the helper
executes or reads, or any directory above it, could be replaced by the agent
user, and only then are the sockets enabled. Any change to the binary,
``helper.toml`` or a unit restarts the sockets and services. An installed
helper is *unchanged* only if it is also healthy (binary present, sockets
enabled and active, staging directory right, safety check passing); otherwise
the install repairs it.

It never installs by itself: a stopped or absent helper is a finding (#303).
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from spark_pulse.agent import bootstrap
from spark_pulse.agent.bootstrap_transport import BootstrapError

__all__ = [
    "CONFIG_PATH",
    "Decision",
    "Facts",
    "HelperDowngrade",
    "HelperPlan",
    "HelperStageMismatch",
    "HelperUnsafe",
    "STAGE_DIR",
    "Step",
    "UNIT_DIR",
    "VERSION_PATH",
    "apply_command",
    "apply_locally",
    "assess",
    "assess_locally",
    "install_over_session",
    "parse_version",
    "plan_install",
    "refuses_downgrade",
    "shipped_version",
    "stage_securely",
    "unsafe_paths",
]

CONFIG_PATH = "/etc/spark-pulse/helper.toml"
#: The shipped version, written by the install (root, 0644) from the file the
#: build left beside the helper: the downgrade check compares two *files*, and
#: no helper binary is ever executed to learn a version.
VERSION_PATH = "/etc/spark-pulse/helper.version"
UNIT_DIR = "/etc/systemd/system"
#: Owned by the agent user, mode 0700: where #302 stages a candidate helper.
STAGE_DIR = "/var/lib/spark-pulse/helper-stage"
STATE_DIR = "/var/lib/spark-pulse"
#: Root's own staging directory is made fresh under this prefix (``mktemp -d``).
ROOT_STAGE_TEMPLATE = "/var/lib/spark-pulse-stage.XXXXXX"

#: ``path -> (mode, uid, gid)``; ``None`` for a path that could not be read.
Stats = dict[str, "tuple[int, int, int] | None"]


class HelperDowngrade(BootstrapError):
    """The installed helper is newer than the one on offer; ``--force`` overrides."""


class HelperUnsafe(BootstrapError):
    """A path the root helper depends on is replaceable by the agent user."""


class HelperStageMismatch(BootstrapError):
    """A file in root's staging directory is not the file the plan describes."""


@dataclass(frozen=True)
class Step:
    """One command run as root, and why."""

    why: str
    argv: tuple[str, ...]

    @property
    def command(self) -> str:
        return shlex.join(self.argv)


@dataclass(frozen=True)
class HelperPlan:
    """Everything an install writes. ``staged`` maps a staged file name to its
    bytes and ``digests`` to its sha256; each ``install`` step reads
    ``<stage>/<name>`` from root's own staging directory."""

    user: str
    group: str
    uid: int
    version: str
    sha256: str
    versioned_path: str
    staged: dict[str, bytes]
    digests: dict[str, str]
    #: unit name -> text, and the config text, for the idempotence comparison.
    units: dict[str, str]
    config: str

    @property
    def sha12(self) -> str:
        return self.sha256[:12]

    @property
    def sockets(self) -> list[str]:
        return sorted(n for n in self.units if n.endswith(".socket"))

    @property
    def services(self) -> list[str]:
        return sorted(n for n in self.units if n.endswith(".service"))

    def install_steps(self, stage: str) -> list[Step]:
        """Everything up to (not including) enabling: sources under ``stage``,
        which must be root's own directory."""
        root = ("-o", "root", "-g", "root")
        binary_dir = str(PurePosixPath(bootstrap.HELPER_BINARY).parent)
        config_dir = str(PurePosixPath(CONFIG_PATH).parent)
        steps = [
            Step(
                "create the root-owned helper directories",
                ("install", "-d", "-m", "0755", *root, binary_dir, config_dir),
            ),
            Step(
                "install the helper binary",
                (
                    "install",
                    "-m",
                    "0755",
                    *root,
                    f"{stage}/spark-pulse-helper",
                    self.versioned_path,
                ),
            ),
            *self.link_steps(PurePosixPath(self.versioned_path).name),
            Step(
                "write helper.toml",
                ("install", "-m", "0644", *root, f"{stage}/helper.toml", CONFIG_PATH),
            ),
        ]
        if "helper.version" in self.staged:
            steps.append(
                Step(
                    "record the helper version",
                    (
                        "install",
                        "-m",
                        "0644",
                        *root,
                        f"{stage}/helper.version",
                        VERSION_PATH,
                    ),
                )
            )
        else:  # an unknown shipped version must not leave a stale one behind
            steps.append(Step("forget a recorded version", ("rm", "-f", VERSION_PATH)))
        for name in sorted(self.units):
            steps.append(
                Step(
                    f"write {name}",
                    (
                        "install",
                        "-m",
                        "0644",
                        *root,
                        f"{stage}/{name}",
                        f"{UNIT_DIR}/{name}",
                    ),
                )
            )
        steps += [
            Step(
                "create the root-owned state directory",
                ("install", "-d", "-m", "0755", *root, STATE_DIR),
            ),
            Step(
                "create the agent's staging directory",
                (
                    "install",
                    "-d",
                    "-m",
                    "0700",
                    "-o",
                    self.user,
                    "-g",
                    self.group,
                    STAGE_DIR,
                ),
            ),
            Step("reload systemd", ("systemctl", "daemon-reload")),
        ]
        return steps

    def link_steps(self, target: str) -> list[Step]:
        """Point ``HELPER_BINARY`` at ``target`` atomically: a symlink under a
        temporary name, then ``mv -T`` over the real one, so the path never
        names nothing (and never a half-written link)."""
        temporary = f"{bootstrap.HELPER_BINARY}.new"
        return [
            Step("stage the helper link", ("ln", "-sfn", target, temporary)),
            Step(
                "point the helper path at it",
                ("mv", "-T", temporary, bootstrap.HELPER_BINARY),
            ),
        ]

    def tracked(self) -> list[str]:
        """The files an install replaces whose previous content is kept."""
        return [
            CONFIG_PATH,
            VERSION_PATH,
            *(f"{UNIT_DIR}/{n}" for n in sorted(self.units)),
        ]

    def snapshot_steps(self, stage: str, existing: "frozenset[str]") -> list[Step]:
        """Copy what is about to be replaced into ``stage``/old, root-side."""
        steps = [
            Step(
                "make a place for the previous files",
                (
                    "install",
                    "-d",
                    "-m",
                    "0700",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    f"{stage}/old",
                ),
            )
        ]
        for path in self.tracked():
            if path in existing:
                name = PurePosixPath(path).name
                steps.append(
                    Step(
                        f"keep the previous {name}",
                        ("cp", "-p", "--", path, f"{stage}/old/{name}"),
                    )
                )
        return steps

    def restore_steps(
        self, stage: str, existing: "frozenset[str]", previous_link: str
    ) -> list[Step]:
        """Put the previous config, units, version record and link back."""
        steps: list[Step] = []
        for path in self.tracked():
            name = PurePosixPath(path).name
            if path in existing:
                steps.append(
                    Step(
                        f"restore the previous {name}",
                        (
                            "install",
                            "-m",
                            "0644",
                            "-o",
                            "root",
                            "-g",
                            "root",
                            f"{stage}/old/{name}",
                            path,
                        ),
                    )
                )
            else:
                steps.append(Step(f"remove the new {name}", ("rm", "-f", "--", path)))
        steps.append(Step("reload systemd", ("systemctl", "daemon-reload")))
        steps += self.link_steps(previous_link)
        return steps

    def activate_steps(self) -> list[Step]:
        """Enable the sockets, then put the helper onto what changed.

        Sockets *and* services are stopped, then only the sockets started. A
        service restarted beside its socket starts with no inherited
        descriptor, tries to bind the path itself and the sandbox refuses it;
        stopped, it is started by the next connection with the socket systemd
        holds. The sockets go down in the same command, so no connection can
        re-activate a service on the old descriptor in between."""
        return [
            Step(
                "enable and start the helper sockets",
                ("systemctl", "enable", "--now", *self.sockets),
            ),
            Step(
                "stop the helper sockets and services so activation restarts them",
                ("systemctl", "stop", *self.sockets, *self.services),
            ),
            Step(
                "start the helper sockets onto what changed",
                ("systemctl", "start", *self.sockets),
            ),
        ]

    def after_check(
        self,
        stats: "Stats",
        agent_gids: frozenset[int] = frozenset(),
        previous_link: str = "",
        stage: str = "",
        existing: "frozenset[str]" = frozenset(),
    ) -> "tuple[list[Step], HelperUnsafe | None]":
        """The one place that decides what follows the safety check, for both
        executors: ``(activate_steps, None)`` when it passes, else
        ``(deactivate_steps, HelperUnsafe)`` — the caller runs each step (a
        failed deactivation is best effort) and raises the error if any."""
        problems = unsafe_paths(self, stats, agent_gids)
        if problems:
            # Put everything the previous helper had back (config, units, the
            # version record, then the link), then stop: never leave the new,
            # unchecked one reachable.
            if previous_link and stage:
                return [
                    *self.restore_steps(stage, existing, previous_link),
                    *self.deactivate_steps(),
                ], HelperUnsafe(
                    "; ".join(problems[:3])
                    + "; the previous files and link "
                    + f"({previous_link}) were restored and the helper left disabled"
                )
            return self.deactivate_steps(), HelperUnsafe(
                "; ".join(problems[:3])
                + "; the files were left in place, with the helper disabled"
            )
        return self.activate_steps(), None

    def deactivate_steps(self) -> list[Step]:
        """Stop the sockets and the services they activated, so a helper that
        was already running does not carry on over unsafe files."""
        return [
            Step(
                "leave the helper sockets disabled",
                ("systemctl", "disable", "--now", *self.sockets),
            ),
            Step("stop the helper services", ("systemctl", "stop", *self.services)),
        ]

    def stale_binaries(self, names: list[str], previous_link: str) -> list[str]:
        """Versioned helper binaries to remove after a successful install:
        every ``spark-pulse-helper-<sha12>`` but the current one and the one
        the link pointed at before (the last known-good). Pure."""
        directory = str(PurePosixPath(bootstrap.HELPER_BINARY).parent)
        keep = {PurePosixPath(self.versioned_path).name, previous_link}
        return [
            f"{directory}/{n}"
            for n in sorted(names)
            if _VERSIONED.fullmatch(n) and n not in keep
        ]

    def prune_step(self, paths: list[str]) -> Step:
        return Step("remove superseded helper binaries", ("rm", "-f", "--", *paths))

    def root_commands(self) -> list[str]:
        """One representative command per distinct *shape* (program, flags and,
        for ``systemctl``, verb) the install runs, so the privilege runner can
        be asked about every one of them up front: a scoped sudoers grant can
        cover ``install -m 0644`` and not ``install -d``."""
        stage = "/var/lib/spark-pulse-stage.PLAN"
        every = [
            Step("stage", ("mktemp", "-d", ROOT_STAGE_TEMPLATE)),
            Step(
                "copy", ("install", "-m", "0600", "-o", "root", "-g", "root", "a", "b")
            ),
            Step("verify", ("sha256sum", f"{stage}/x")),
            Step("clean", ("rm", "-rf", stage)),
            *self.snapshot_steps(stage, frozenset(self.tracked())),
            *self.restore_steps(stage, frozenset(self.tracked()), "x"),
            *self.install_steps(stage),
            *self.activate_steps(),
            *self.deactivate_steps(),
            self.prune_step([f"{stage}/old"]),
        ]
        seen: dict[str, str] = {}
        for step in every:
            flags = " ".join(a for a in step.argv[1:] if a.startswith("-"))
            verb = step.argv[1] if step.argv[0] == "systemctl" else ""
            seen.setdefault(f"{step.argv[0]} {verb} {flags}", step.command)
        return list(seen.values())

    def checked_paths(self) -> list[str]:
        """Every path whose replacement by the agent user would give it root:
        the files, the directories they are in, and every parent up to ``/``."""
        files = [
            bootstrap.HELPER_BINARY,
            self.versioned_path,
            CONFIG_PATH,
            *([VERSION_PATH] if "helper.version" in self.staged else []),
            *(f"{UNIT_DIR}/{n}" for n in sorted(self.units)),
        ]
        found: dict[str, None] = dict.fromkeys(files)
        for start in (
            str(PurePosixPath(bootstrap.HELPER_BINARY).parent),
            str(PurePosixPath(CONFIG_PATH).parent),
            UNIT_DIR,
            STATE_DIR,
        ):
            current = PurePosixPath(start)
            found[str(current)] = None
            for parent in current.parents:
                found[str(parent)] = None
        return list(found)

    def stat_targets(self) -> list[str]:
        return [*self.checked_paths(), STAGE_DIR]

    def preflight_paths(self) -> list[str]:
        """The directories the install writes into that it does *not* itself
        create or repair as root, and every ancestor of the ones it does: the
        unit directory and its parents, and the parents of the binary, config
        and state directories (``install -d -o root`` fixes those three, not
        what they hang from). Checked before anything is written."""
        found: dict[str, None] = {}
        own = [
            str(PurePosixPath(bootstrap.HELPER_BINARY).parent),
            str(PurePosixPath(CONFIG_PATH).parent),
            STATE_DIR,
        ]
        for start in own:
            for parent in PurePosixPath(start).parents:
                found[str(parent)] = None
        found[UNIT_DIR] = None
        for parent in PurePosixPath(UNIT_DIR).parents:
            found[str(parent)] = None
        return list(found)


class HelperSwitchInvalid(BootstrapError):
    """``helper.toml`` has an ``allow_unsigned_updates`` line that is neither
    ``true`` nor ``false``: refused, never rewritten to ``true`` (#356)."""


def _switch_value(config: str | None) -> str | None:
    """The text after ``allow_unsigned_updates =`` (the last such line, as the
    helper reads it), or ``None`` when the key is absent."""
    found = None
    for raw in (config or "").splitlines():
        key, sep, value = raw.split("#", 1)[0].partition("=")
        if sep and key.strip() == "allow_unsigned_updates":
            found = value.strip()
    return found


#: Said by every install that writes the switch ``true`` (#356).
UNSIGNED_NOTICE = "helper updates are unsigned until release signing lands; set allow_unsigned_updates = false in /etc/spark-pulse/helper.toml to require a reinstall instead"


def switch_of(config: str | None) -> bool | None:
    """``allow_unsigned_updates`` as a ``helper.toml`` text sets it: ``True`` or
    ``False`` when it says so, ``None`` when the key is absent or is neither
    (:func:`with_existing_switch` refuses the latter)."""
    return {"true": True, "false": False}.get(_switch_value(config) or "")


def with_existing_switch(plan: HelperPlan, facts: "Facts") -> HelperPlan:
    """``plan`` with root's switch kept as the node has it: a node whose
    ``helper.toml`` says ``allow_unsigned_updates = false`` keeps it ``false``
    through a reinstall, because only root turns it back on (#356). Any other
    state (absent, ``true``, no file) installs the default. A line that is
    neither ``true`` nor ``false`` is refused (:class:`HelperSwitchInvalid`),
    never replaced."""
    value = _switch_value(facts.config)
    if value is not None and value not in ("true", "false"):
        raise HelperSwitchInvalid(
            f"{CONFIG_PATH} has allow_unsigned_updates = {value!r}, which is "
            "neither true nor false: fix it on the node, then install again"
        )
    if switch_of(facts.config) is not False:
        return plan
    config = bootstrap.render_helper_config(plan.uid, allow_unsigned_updates=False)
    if config == plan.config:
        return plan
    return replace(
        plan,
        config=config,
        staged={**plan.staged, "helper.toml": config.encode()},
        digests={
            **plan.digests,
            "helper.toml": hashlib.sha256(config.encode()).hexdigest(),
        },
    )


def plan_install(
    binary: bytes, *, user: str, group: str, uid: int, home: str, version: str
) -> HelperPlan:
    """Render an install of ``binary`` for the agent ``user`` (pure)."""
    units = bootstrap.render_helper_units(uid, group, home)
    sha = hashlib.sha256(binary).hexdigest()
    config = bootstrap.render_helper_config(uid)
    staged = {"spark-pulse-helper": binary, "helper.toml": config.encode()}
    if version:
        staged["helper.version"] = f"{version}\n".encode()
    staged.update({name: text.encode() for name, text in units.items()})
    return HelperPlan(
        user=user,
        group=group,
        uid=uid,
        version=version,
        sha256=sha,
        versioned_path=f"{bootstrap.HELPER_BINARY}-{sha[:12]}",
        staged=staged,
        digests={n: hashlib.sha256(d).hexdigest() for n, d in staged.items()},
        units=units,
        config=config,
    )


_VERSION = re.compile(
    r"v?(\d+(?:\.\d+)*)"
    r"(?:(?:\.|-)?(dev|alpha|a|beta|b|rc|c|preview|pre)(?:[.\-]?(\d+))?)?"
    r"(?:\+[0-9A-Za-z.\-]+)?",
    re.IGNORECASE,
)
# PEP 440's order: dev < a < b < rc < the release itself.
_PHASES = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "c": 3,
    "rc": 3,
    "pre": 3,
    "preview": 3,
}
_VERSIONED = re.compile(r"spark-pulse-helper-[0-9a-f]{12}")


def parse_version(text: str) -> tuple[tuple[int, ...], tuple[int, int]] | None:
    """``(numbers, phase)`` of the first whitespace-separated field of ``text``
    that is a whole version (``spark-pulse-helper 2.9.1`` reads ``2.9.1``;
    text after it is ignored), semver or PEP 440, or ``None`` when no field
    is: a field with something after the numbers that is not a known
    pre-release is not read as a release. ``2.6.0.dev3``, ``2.6.0rc1`` and
    ``2.6.0-rc.1`` are pre-releases, phase ``(0, 3)``, ``(3, 1)`` and
    ``(3, 1)``; a release is ``(4, 0)``, above every one of them."""
    for word in (text or "").split():
        found = _VERSION.fullmatch(word)
        if found:
            break
    else:
        return None
    numbers = tuple(int(p) for p in found.group(1).split("."))
    if not found.group(2):
        return numbers, (4, 0)
    return numbers, (_PHASES[found.group(2).lower()], int(found.group(3) or 0))


def refuses_downgrade(installed_line: str, shipped: str) -> bool:
    """Whether replacing ``installed_line`` (its ``--version`` output) with
    ``shipped`` would go backwards. Numbers are padded to one length, so
    ``2.9`` and ``2.9.0`` are the same version, and a pre-release is below its
    release in PEP 440's order. Unknown either side is never a refusal."""
    have, want = parse_version(installed_line), parse_version(shipped)
    if not (have and want):
        return False
    width = max(len(have[0]), len(want[0]))

    def padded(v: tuple[tuple[int, ...], tuple[int, int]]):
        return v[0] + (0,) * (width - len(v[0])), v[1]

    return padded(have) > padded(want)


def shipped_version(binary: Any) -> str:
    """The shipped helper's version, read from the ``.version`` file the build
    wrote beside it (the baked ``SPARK_PULSE_VERSION``), as a dotted number, or
    ``""`` when there is none: unknown, which skips the downgrade check and is
    never replaced by a guess. No binary is executed to learn it."""
    from spark_pulse.agent.bundle import helper_version_of

    return helper_version_of(binary)


# ── What is on a machine, and what to do about it ────────────────────────────


@dataclass
class Facts:
    """What a machine says about its helper, read without privilege."""

    link: str = ""
    config: str | None = None
    units: dict[str, str | None] = field(default_factory=dict)
    #: The text of ``/etc/spark-pulse/helper.version``; empty when unrecorded.
    recorded_version: str = ""
    #: socket name -> (enabled, active)
    sockets: dict[str, tuple[bool, bool]] = field(default_factory=dict)
    stats: Stats = field(default_factory=dict)
    agent_gids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Decision:
    action: str  # "unchanged" | "install"
    reasons: list[str]
    notes: list[str] = field(default_factory=list)


def unsafe_paths(
    plan: HelperPlan, stats: Stats, agent_gids: frozenset[int] = frozenset()
) -> list[str]:
    """Reasons the install is unsafe, from ``path -> (mode, uid, gid)``. Pure.

    Every checked path must be root's. Other-writable is always unsafe;
    group-writable only if the agent user is in that group (``agent_gids``), so
    the usual ``root:staff`` or ``root:adm`` 0775 directory is not a false
    alarm. A path that could not be read is a failure naming the path. The
    staging directory must be the agent's own at 0700.
    """
    problems: list[str] = []
    for path in plan.checked_paths():
        got = stats.get(path)
        if got is None:
            problems.append(f"{path} is missing or could not be inspected")
            continue
        mode, uid, gid = got
        if uid != 0:
            problems.append(f"{path} is owned by uid {uid}, not root")
        elif mode & 0o002:
            problems.append(f"{path} is other-writable (mode {mode:o})")
        elif mode & 0o020 and gid in agent_gids:
            problems.append(
                f"{path} is writable by group {gid}, which {plan.user} is in "
                f"(mode {mode:o})"
            )
    staged = stats.get(STAGE_DIR)
    if staged is None or (staged[0], staged[1]) != (0o700, plan.uid):
        problems.append(f"{STAGE_DIR} is not the agent's own at mode 0700")
    return problems


def existing_files(plan: HelperPlan, facts: Facts) -> frozenset[str]:
    """Which tracked files are on the machine now (from what was read)."""
    present = {p for p in plan.tracked() if p.startswith(UNIT_DIR)}
    present = {p for p in present if facts.units.get(PurePosixPath(p).name) is not None}
    if facts.config is not None:
        present.add(CONFIG_PATH)
    if facts.recorded_version:
        present.add(VERSION_PATH)
    return frozenset(present)


def unsafe_before_writing(
    plan: HelperPlan, stats: Stats, agent_gids: frozenset[int] = frozenset()
) -> list[str]:
    """Reasons to write *nothing*: a directory the install writes into, or one
    of their ancestors, that the agent user could replace. Pure. A path that does
    not exist yet is skipped (the install creates it as root); one that exists
    and is not root's, other-writable, or group-writable by a group the agent
    user is in, is a problem."""
    problems: list[str] = []
    for path in plan.preflight_paths():
        got = stats.get(path)
        if got is None:
            continue
        mode, uid, gid = got
        if uid != 0:
            problems.append(f"{path} is owned by uid {uid}, not root")
        elif mode & 0o002:
            problems.append(f"{path} is other-writable (mode {mode:o})")
        elif mode & 0o020 and gid in agent_gids:
            problems.append(
                f"{path} is writable by group {gid}, which {plan.user} is in "
                f"(mode {mode:o})"
            )
    return problems


def assess(plan: HelperPlan, facts: Facts, *, force: bool = False) -> Decision:
    """The one decision both executors make.

    ``plan`` is the one :func:`with_existing_switch` resolved against ``facts``
    (callers do that once, before this).

    Refuses a downgrade (:class:`HelperDowngrade`) unless ``force``. Otherwise
    ``unchanged`` only when the helper is installed, current *and* healthy:
    the versioned binary present, the sockets enabled and active, the staging
    directory right and the safety check passing. Anything less is an
    ``install``, which repairs it.
    """
    if (
        not force
        and facts.link
        and refuses_downgrade(facts.recorded_version, plan.version)
    ):
        raise HelperDowngrade(
            f"the installed helper ({facts.recorded_version.strip()}) is newer than "
            f"{plan.version}; `spark-pulse install-helper --force` replaces it"
        )
    notes: list[str] = []
    if not force and facts.link:
        recorded = facts.recorded_version.strip()
        if not recorded:
            notes.append("downgrade check skipped: no recorded version on the node")
        elif not parse_version(recorded):
            notes.append(
                f"downgrade check skipped: the recorded version {recorded!r} is not a version"
            )
        elif not plan.version:
            notes.append("downgrade check skipped: shipped version unknown")
        elif not parse_version(plan.version):
            notes.append(
                f"downgrade check skipped: the shipped version {plan.version!r} is not a version"
            )
    if force:
        return Decision(
            "install", ["--force: reinstalling with no checks of the old one"], notes
        )
    if not facts.link:
        return Decision("install", ["the helper is not installed"], notes)
    reasons: list[str] = []
    if plan.version and facts.recorded_version.strip() != plan.version:
        reasons.append(f"{VERSION_PATH} does not record {plan.version}")
    if facts.link != PurePosixPath(plan.versioned_path).name:
        reasons.append(f"the installed binary is not {plan.sha12}")
    if facts.config != plan.config:
        reasons.append("helper.toml differs (a different agent uid?)")
    reasons += [
        f"{name} differs"
        for name, text in plan.units.items()
        if facts.units.get(name) != text
    ]
    reasons += [
        f"{name} is not enabled and active"
        for name in plan.sockets
        if facts.sockets.get(name) != (True, True)
    ]
    reasons += unsafe_paths(plan, facts.stats, facts.agent_gids)
    return Decision("install" if reasons else "unchanged", reasons, notes)


def _parse_stat(text: str) -> Stats:
    """``stat -L -c '%a %u %g %n'`` output, keyed by the path each line names
    (never by position: a path that failed prints nothing on stdout)."""
    out: Stats = {}
    for line in text.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and all(f.isdigit() for f in fields[:3]):
            out[fields[3]] = (int(fields[0], 8), int(fields[1]), int(fields[2]))
    return out


def _parse_sums(text: str) -> dict[str, str]:
    """``sha256sum`` output as ``file name -> digest``."""
    sums: dict[str, str] = {}
    for line in text.splitlines():
        digest, _, path = line.strip().partition("  ")
        if digest and path:
            sums[PurePosixPath(path).name] = digest
    return sums


def _check_sums(plan: HelperPlan, text: str) -> None:
    got = _parse_sums(text)
    for name, want in plan.digests.items():
        if got.get(name) != want:
            raise HelperStageMismatch(
                f"{name} in root's staging directory is not the file the control "
                "plane sent; nothing was installed"
            )


LOCAL_TIMEOUT = 10  # seconds, for every subprocess read locally
STAT_FORMAT = "'%a %u %g %n'"


# ── A peer, over the bootstrap session ───────────────────────────────────────


async def _read(session: Any, path: str) -> str | None:
    got = await session.run(f"cat {shlex.quote(path)}")
    return got.stdout if got.ok else None


async def _stats(
    session: Any, plan: HelperPlan, targets: list[str] | None = None
) -> Stats:
    targets = plan.stat_targets() if targets is None else targets
    seen = await session.run(
        f"stat -L -c {STAT_FORMAT} -- " + " ".join(shlex.quote(p) for p in targets)
    )
    parsed = _parse_stat(seen.stdout)
    return {p: parsed.get(p) for p in targets}


async def _gather(session: Any, plan: HelperPlan) -> Facts:
    facts = Facts()
    facts.link = (
        await session.run(f"readlink {shlex.quote(bootstrap.HELPER_BINARY)}")
    ).stdout.strip()
    facts.config = await _read(session, CONFIG_PATH)
    facts.units = {n: await _read(session, f"{UNIT_DIR}/{n}") for n in plan.units}
    facts.recorded_version = (await _read(session, VERSION_PATH) or "").strip()
    for name in plan.sockets:
        enabled = await session.run(f"systemctl is-enabled {name}")
        active = await session.run(f"systemctl is-active {name}")
        facts.sockets[name] = (
            enabled.stdout.strip() == "enabled",
            active.stdout.strip() == "active",
        )
    facts.stats = await _stats(session, plan)
    groups = await session.run("id -G")
    facts.agent_gids = frozenset(int(g) for g in groups.stdout.split() if g.isdigit())
    return facts


async def install_over_session(
    session: Any,
    runner: Any,
    plan: HelperPlan,
    *,
    staging: str,
    force: bool = False,
) -> dict[str, Any]:
    """Run ``plan`` on a peer as root through ``runner``; report, never raise.

    Returns ``{"status": installed|unchanged|skipped|failed, "reason", "steps",
    "version", "sha256"}``. A node whose root cannot run *every* command the
    plan uses is ``skipped`` with why, before anything is written; an install
    that began and broke (a declined sudo included, naming what was already
    written) is ``failed``; neither stops the onboarding that called it.
    """
    from spark_pulse.agent.bootstrap_probe import SudoDeclined

    result: dict[str, Any] = {
        "status": "skipped",
        "reason": "",
        "version": plan.version,
        "sha256": plan.sha256,
        "steps": [],
    }
    root_stage = ""
    try:
        for command in plan.root_commands():
            if not runner.can(command):
                result["reason"] = (
                    f"no root through systemd for `{command.split()[0]}`: "
                    f"{runner.why_not(command)}"
                )
                return result

        facts = await _gather(session, plan)
        try:
            plan = with_existing_switch(plan, facts)
        except HelperSwitchInvalid as exc:
            result.update(reason=str(exc), refused="invalid_switch")
            return result
        try:
            decision = assess(plan, facts, force=force)
        except HelperDowngrade as exc:
            result.update(reason=str(exc), refused="downgrade")
            return result
        if decision.notes:
            result["note"] = "; ".join(decision.notes)
        if decision.action == "unchanged":
            result.update(status="unchanged", reason="already installed and healthy")
            return result

        before = unsafe_before_writing(
            plan,
            await _stats(session, plan, plan.preflight_paths()),
            facts.agent_gids,
        )
        if before:
            result.update(
                status="failed",
                reason="nothing was written, and a running helper was left as it "
                "was: " + "; ".join(before[:3]),
            )
            return result

        async def root(step: Step) -> Any:
            done = await runner.run(step.command, why=step.why, timeout=120)
            if not done.ok:
                raise BootstrapError(
                    f"{step.why}: {(done.stderr or done.stdout).strip()[:300]}"
                )
            result["steps"].append(step.why)
            return done

        made = await root(
            Step(
                "create a root-only staging directory",
                ("mktemp", "-d", ROOT_STAGE_TEMPLATE),
            )
        )
        root_stage = made.stdout.strip()
        if not root_stage.startswith("/"):
            raise BootstrapError("mktemp did not name a staging directory")
        for name, data in plan.staged.items():
            await session.upload(data, f"{staging}/{name}", mode=0o600)
            await root(
                Step(
                    f"copy {name} into root's staging directory",
                    (
                        "install",
                        "-m",
                        "0600",
                        "-o",
                        "root",
                        "-g",
                        "root",
                        f"{staging}/{name}",
                        f"{root_stage}/{name}",
                    ),
                )
            )
        sums = await root(
            Step(
                "verify the staged files",
                ("sha256sum", *(f"{root_stage}/{n}" for n in plan.staged)),
            )
        )
        _check_sums(plan, sums.stdout)

        existing = existing_files(plan, facts)
        for step in plan.snapshot_steps(root_stage, existing):
            await root(step)
        for step in plan.install_steps(root_stage):
            await root(step)

        steps, unsafe = plan.after_check(
            await _stats(session, plan),
            facts.agent_gids,
            facts.link,
            root_stage,
            existing,
        )
        if unsafe is not None:
            for step in steps:
                try:
                    await root(step)
                except Exception:  # best effort: nothing was enabled by us yet
                    pass
            raise unsafe
        for step in steps:
            await root(step)
        await _prune_session(session, root, plan, facts.link)
    except SudoDeclined as exc:
        written = ", ".join(result["steps"]) or "nothing"
        result.update(
            status="failed",
            reason=f"root was declined ({exc.reason}) after: {written}",
        )
        return result
    except Exception as exc:  # an install that breaks never breaks onboarding
        result.update(status="failed", reason=str(exc) or type(exc).__name__)
        return result
    finally:
        await _cleanup(session, runner, plan, staging, root_stage)
    result.update(status="installed", reason="")
    return result


async def _prune_session(session: Any, root: Any, plan: HelperPlan, previous: str):
    """Remove superseded versioned binaries; never fails the install."""
    try:
        listing = await session.run(
            f"ls -1 {shlex.quote(str(PurePosixPath(bootstrap.HELPER_BINARY).parent))}"
        )
        stale = plan.stale_binaries(listing.stdout.split(), previous)
        if stale:
            await root(plan.prune_step(stale))
    except Exception:  # housekeeping, not the install
        pass


async def _cleanup(
    session: Any, runner: Any, plan: HelperPlan, staging: str, root_stage: str
) -> None:
    try:
        for name in plan.staged:
            await session.run(f"rm -f {shlex.quote(f'{staging}/{name}')}")
        if root_stage:
            await runner.run(
                f"rm -rf {shlex.quote(root_stage)}", why="remove root's staging"
            )
    except Exception:  # cleanup never changes the outcome
        pass


# ── The control node: the same decision, read locally ────────────────────────


def stage_securely(plan: HelperPlan) -> str:
    """Write the plan's files into a fresh directory only this process can enter
    (``tempfile.mkdtemp``: new, 0700, owned by whoever runs this) and return it.

    Every file is created ``O_EXCL | O_NOFOLLOW`` so nothing pre-planted — a
    symlink, an existing file — is ever written through: when this runs as root
    it never writes into a path somebody else controls. The caller removes the
    directory (the binary included) when it is done.
    """
    import tempfile

    stage = tempfile.mkdtemp(prefix="spark-pulse-helper-")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for name, data in plan.staged.items():
            fd = os.open(os.path.join(stage, name), flags, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return stage


def _read_local(path: str) -> str | None:
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def installed_link() -> str:
    try:
        return os.readlink(bootstrap.HELPER_BINARY)
    except OSError:
        return ""


def _stat_local(path: str) -> tuple[int, int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mode & 0o7777, info.st_uid, info.st_gid


def _agent_gids_local(user: str) -> frozenset[int]:
    import pwd

    try:
        return frozenset(os.getgrouplist(user, pwd.getpwnam(user).pw_gid))
    except (KeyError, OSError):
        return frozenset()


def gather_locally(plan: HelperPlan, run: Callable[..., Any] | None = None) -> Facts:
    """Read this machine's helper facts, unprivileged. The installed version is
    the recorded file's, never a helper's own ``--version``; an unrecorded one
    is unknown (never a refusal). Every subprocess has a timeout."""
    run = run or subprocess.run
    facts = Facts(
        link=installed_link(),
        config=_read_local(CONFIG_PATH),
        units={n: _read_local(f"{UNIT_DIR}/{n}") for n in plan.units},
        stats={p: _stat_local(p) for p in plan.stat_targets()},
        agent_gids=_agent_gids_local(plan.user),
    )
    facts.recorded_version = (_read_local(VERSION_PATH) or "").strip()
    for name in plan.sockets:
        try:
            enabled = run(
                ["systemctl", "is-enabled", name],
                capture_output=True,
                text=True,
                timeout=LOCAL_TIMEOUT,
            )
            active = run(
                ["systemctl", "is-active", name],
                capture_output=True,
                text=True,
                timeout=LOCAL_TIMEOUT,
            )
            facts.sockets[name] = (
                enabled.stdout.strip() == "enabled",
                active.stdout.strip() == "active",
            )
        except (OSError, subprocess.SubprocessError):
            facts.sockets[name] = (False, False)
    return facts


def assess_locally(
    plan: HelperPlan, *, force: bool = False, run: Callable[..., Any] | None = None
) -> Decision:
    """What ``install-helper`` would do on this machine (the print mode)."""
    facts = gather_locally(plan, run)
    return assess(with_existing_switch(plan, facts), facts, force=force)


def control_agent_user(run: Callable[..., Any] | None = None) -> str:
    """The account the control node's agent runs as: the system unit's
    ``User=`` (``systemctl show``), else the invoking account when the user
    unit is installed, else ``""`` (unknown). Every subprocess has a timeout."""
    run = run or subprocess.run
    try:
        shown = run(
            ["systemctl", "show", "spark-pulse.service", "-p", "User", "--value"],
            capture_output=True,
            text=True,
            timeout=LOCAL_TIMEOUT,
        )
        name = (shown.stdout or "").strip() if shown.returncode == 0 else ""
        if name:
            return name
    except (OSError, subprocess.SubprocessError):
        pass
    import pwd

    try:
        invoker = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
        home = pwd.getpwnam(invoker).pw_dir
    except KeyError:
        return ""
    unit = Path(home) / ".config" / "systemd" / "user" / "spark-pulse.service"
    try:
        return invoker if unit.exists() else ""
    except OSError:  # an unreadable home is unknown, not an error
        return ""


def apply_command(user: str, *, force: bool = False, binary: str | None = None) -> str:
    """The one command to run as root, spelled so it works under ``sudo`` (the
    absolute path of the executable, since a virtualenv is not on root's PATH)."""
    found = shutil.which("spark-pulse")
    exe = (
        shlex.quote(found)
        if found
        else shlex.join(
            [sys.executable, "-c", "from spark_pulse.cli import main; main()"]
        )
    )
    parts = [exe, "install-helper", "--apply", "--agent-user", shlex.quote(user)]
    if force:
        parts.append("--force")
    if binary:
        parts += ["--binary", shlex.quote(binary)]
    path = root_python_path()
    env = f"env PYTHONPATH={shlex.quote(path)} " if path else ""
    return "sudo " + env + " ".join(parts)


def root_python_path() -> str:
    """The directory holding the ``spark_pulse`` package when root's python
    would not find it there, else ``""``: a ``pip install --user`` (or an
    editable checkout) lives outside root's default path, while a virtualenv
    and a system install need nothing (a venv's entry point runs its own
    interpreter)."""
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return ""
    import sysconfig

    here = Path(__file__).resolve().parents[2]
    system = {
        Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")
    } | {Path("/usr/lib/python3/dist-packages")}
    return "" if here in system else str(here)


def apply_locally(
    plan: HelperPlan,
    *,
    force: bool = False,
    run: Callable[..., Any] | None = None,
    notes: list[str] | None = None,
) -> str:
    """Make the same decision as print mode, then do it under ``sudo``: a fresh
    private staging directory (:func:`stage_securely`), root's own directory
    and a digest check there, the install, the safety check, and only then
    enabling (or, when the check fails, deactivating, exactly as a peer does).

    Returns ``installed`` or ``unchanged``. Refuses a downgrade unless
    ``force`` (:class:`HelperDowngrade`); ``force`` also reinstalls an
    identical helper, with no signature check of any kind (root-initiated:
    the compromise-recovery path, #302 and #297).
    """
    run = run or subprocess.run
    facts = gather_locally(plan, run)
    plan = with_existing_switch(plan, facts)
    decision = assess(plan, facts, force=force)
    if notes is not None:
        notes.extend(decision.notes)
        if decision.action != "unchanged" and switch_of(plan.config) is True:
            notes.append(UNSIGNED_NOTICE)
    if decision.action == "unchanged":
        return "unchanged"

    def sudo(argv: tuple[str, ...] | list[str], *, capture: bool = False) -> str:
        done = run(
            ["sudo", *argv],
            check=True,
            **({"capture_output": True, "text": True} if capture else {}),
        )
        return str(getattr(done, "stdout", "") or "") if capture else ""

    before = unsafe_before_writing(
        plan,
        {p: _stat_local(p) for p in plan.preflight_paths()},
        facts.agent_gids,
    )
    if before:
        raise HelperUnsafe(
            "nothing was written, and a running helper was left as it was: "
            + "; ".join(before[:3])
        )

    stage = stage_securely(plan)
    root_stage = ""
    try:
        root_stage = sudo(["mktemp", "-d", ROOT_STAGE_TEMPLATE], capture=True).strip()
        if not root_stage.startswith("/"):
            raise BootstrapError("mktemp did not name a staging directory")
        for name in plan.staged:
            sudo(
                [
                    "install",
                    "-m",
                    "0600",
                    "-o",
                    "root",
                    "-g",
                    "root",
                    os.path.join(stage, name),
                    f"{root_stage}/{name}",
                ]
            )
        sums = sudo(
            ["sha256sum", *(f"{root_stage}/{n}" for n in plan.staged)], capture=True
        )
        _check_sums(plan, sums)
        existing = existing_files(plan, facts)
        for step in plan.snapshot_steps(root_stage, existing):
            sudo(step.argv)
        for step in plan.install_steps(root_stage):
            sudo(step.argv)
        steps, unsafe = plan.after_check(
            {p: _stat_local(p) for p in plan.stat_targets()},
            facts.agent_gids,
            facts.link,
            root_stage,
            existing,
        )
        if unsafe is not None:
            for step in steps:
                try:
                    sudo(step.argv)
                except Exception:  # best effort: nothing was enabled by us yet
                    pass
            raise unsafe
        for step in steps:
            sudo(step.argv)
        try:  # housekeeping, not the install
            directory = os.path.dirname(bootstrap.HELPER_BINARY)
            stale = plan.stale_binaries(os.listdir(directory), facts.link)
            if stale:
                sudo(plan.prune_step(stale).argv)
        except Exception:
            pass
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if root_stage:
            try:
                sudo(["rm", "-rf", root_stage])
            except Exception:
                pass
    return "installed"
