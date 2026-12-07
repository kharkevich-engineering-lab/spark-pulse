"""Installing the privileged helper's two root services (#250).

The helper runs as root, so it is installed the way the agent is not: the agent
is the operator's and ``InstallBundle`` writes into a tree that operator owns,
while a root service must never execute a binary the operator's account can
replace. Everything this module puts down is therefore root-owned, and the one
thing it hands to the agent user is the staging directory the signed update
(#302) will use.

**One plan, two executors.** :func:`plan_install` is pure: from the binary, the
agent user and the version it renders every file, its digest and every command.
A peer runs it over the bootstrap SSH session through the installer's
privilege runner (:func:`install_over_session`, called by
``bootstrap._install_helper``); the control node is never reached over SSH, so
``spark-pulse install-helper`` prints the same commands as a shell script and,
with ``--apply``, runs them (:func:`render_script`, :func:`apply_locally`). The
binary lands at ``<HELPER_BINARY>-<sha12>`` and ``HELPER_BINARY`` (the path the
units' ``ExecStart=`` names) is a symlink to it, in a directory only root can
write.

**Root stages what root installs.** Files arrive in the operator's own
directory, where the operator could swap one between upload and install. So
root creates a fresh 0700 root:root directory, copies the files into it,
verifies their sha256 *there* against the digests the control plane computed,
and installs only from that directory. **Check before enabling**: the units are
written, then :func:`unsafe_paths` is asked whether anything the helper
executes or reads, or any directory above it, could be replaced by the agent
user (or by group/other), and only then are the sockets enabled. Any change to
the binary, ``helper.toml`` or a unit restarts the services and sockets (a new
``agent_uid`` changes the socket's group and the config the helper reads).

It never installs by itself: a stopped or absent helper is a finding (#303).
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable

from spark_pulse.agent import bootstrap
from spark_pulse.agent.bootstrap_transport import BootstrapError

__all__ = [
    "CONFIG_PATH",
    "HelperDowngrade",
    "HelperPlan",
    "HelperStageMismatch",
    "HelperUnsafe",
    "STAGE_DIR",
    "Step",
    "UNIT_DIR",
    "apply_locally",
    "install_over_session",
    "parse_version",
    "plan_install",
    "refuses_downgrade",
    "render_script",
    "unsafe_paths",
]

CONFIG_PATH = "/etc/spark-pulse/helper.toml"
UNIT_DIR = "/etc/systemd/system"
#: Owned by the agent user, mode 0700: where #302 stages a candidate helper.
STAGE_DIR = "/var/lib/spark-pulse/helper-stage"
STATE_DIR = "/var/lib/spark-pulse"
#: Root's own staging directory is made fresh under this prefix (``mktemp -d``).
ROOT_STAGE_TEMPLATE = "/var/lib/spark-pulse-stage.XXXXXX"
COST = "no eBPF telemetry or privileged repairs on this node"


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
            Step(
                "point the helper path at it",
                (
                    "ln",
                    "-sfn",
                    PurePosixPath(self.versioned_path).name,
                    bootstrap.HELPER_BINARY,
                ),
            ),
            Step(
                "write helper.toml",
                ("install", "-m", "0644", *root, f"{stage}/helper.toml", CONFIG_PATH),
            ),
        ]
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
                "create the state directory", ("mkdir", "-p", "-m", "0755", STATE_DIR)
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

    def activate_steps(self) -> list[Step]:
        """Enable the sockets, then restart whatever is already running onto
        the new binary, config and units (``try-restart`` starts nothing)."""
        return [
            Step(
                "enable and start the helper sockets",
                ("systemctl", "enable", "--now", *self.sockets),
            ),
            Step(
                "restart the helper onto what changed",
                ("systemctl", "try-restart", *self.sockets, *self.services),
            ),
        ]

    def deactivate_step(self) -> Step:
        return Step(
            "leave the helper sockets disabled",
            ("systemctl", "disable", "--now", *self.sockets),
        )

    def checked_paths(self) -> list[str]:
        """Every path whose replacement by the agent user would give it root:
        the files, the directories they are in, and every parent up to ``/``."""
        files = [
            bootstrap.HELPER_BINARY,
            self.versioned_path,
            CONFIG_PATH,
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


def plan_install(
    binary: bytes, *, user: str, group: str, uid: int, home: str, version: str
) -> HelperPlan:
    """Render an install of ``binary`` for the agent ``user`` (pure)."""
    units = bootstrap.render_helper_units(uid, group, home)
    sha = hashlib.sha256(binary).hexdigest()
    config = bootstrap.render_helper_config(uid)
    staged = {"spark-pulse-helper": binary, "helper.toml": config.encode()}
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


_VERSION = re.compile(r"(\d+(?:\.\d+)*)")


def parse_version(text: str) -> tuple[int, ...] | None:
    """The first dotted number in ``text`` (``spark-pulse-helper 2.9.1``)."""
    found = _VERSION.search(text or "")
    return tuple(int(p) for p in found.group(1).split(".")) if found else None


def refuses_downgrade(installed_line: str, shipped: str) -> bool:
    """Whether replacing ``installed_line`` (its ``--version`` output) with
    ``shipped`` would go backwards. Unknown either side is never a refusal."""
    have, want = parse_version(installed_line), parse_version(shipped)
    return bool(have and want and have > want)


def unsafe_paths(
    plan: HelperPlan, stats: dict[str, tuple[int, int] | None]
) -> list[str]:
    """Reasons the install is unsafe, from ``path -> (mode, uid)`` (``None``
    for a path that could not be read). Pure.

    Every checked path must be root's and not group- or other-writable, so the
    agent user (whatever its groups) cannot replace it or anything above it;
    the staging directory must be the agent's own at 0700.
    """
    problems: list[str] = []
    for path in plan.checked_paths():
        got = stats.get(path)
        if got is None:
            problems.append(f"{path} could not be inspected")
            continue
        mode, uid = got
        if uid != 0:
            problems.append(f"{path} is owned by uid {uid}, not root")
        elif mode & 0o022:
            problems.append(f"{path} is group- or other-writable (mode {mode:o})")
    staged = stats.get(STAGE_DIR)
    if staged is None or staged != (0o700, plan.uid):
        problems.append(f"{STAGE_DIR} is not the agent's own at mode 0700")
    return problems


def _stat_targets(plan: HelperPlan) -> list[str]:
    return [*plan.checked_paths(), STAGE_DIR]


def _parse_stat(paths: list[str], text: str) -> dict[str, tuple[int, int] | None]:
    """``stat -L -c '%a %u'`` output, one line per path in order."""
    out: dict[str, tuple[int, int] | None] = {p: None for p in paths}
    for path, line in zip(paths, text.splitlines()):
        fields = line.split()
        if len(fields) == 2 and all(f.isdigit() for f in fields):
            out[path] = (int(fields[0], 8), int(fields[1]))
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


def _unchanged(
    plan: HelperPlan, link: str, config: str | None, units: dict[str, str | None]
) -> bool:
    return (
        link == PurePosixPath(plan.versioned_path).name
        and config == plan.config
        and all(units.get(n) == text for n, text in plan.units.items())
    )


# ── A peer, over the bootstrap session ───────────────────────────────────────


async def install_over_session(
    session: Any,
    runner: Any,
    plan: HelperPlan,
    *,
    staging: str,
    is_root_login: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Run ``plan`` on a peer as root through ``runner``; report, never raise.

    Returns ``{"status": installed|unchanged|skipped|failed, "reason", "steps",
    "version", "sha256"}``. A node that cannot reach root is ``skipped`` with
    why; an install that began and broke (anything at all) is ``failed``;
    neither stops the onboarding that called it.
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
        probe = "install -m 0644 -o root -g root"
        if not runner.can(probe):
            result["reason"] = f"no root through systemd: {runner.why_not(probe)}"
            return result

        link = (
            await session.run(f"readlink {shlex.quote(bootstrap.HELPER_BINARY)}")
        ).stdout.strip()
        config = await _read(session, CONFIG_PATH)
        units = {n: await _read(session, f"{UNIT_DIR}/{n}") for n in plan.units}
        if not force and _unchanged(plan, link, config, units):
            result.update(status="unchanged", reason="already installed and current")
            return result
        if not force and link:
            have = await session.run(
                f"{shlex.quote(bootstrap.HELPER_BINARY)} --version"
            )
            if have.ok and refuses_downgrade(have.stdout, plan.version):
                result["reason"] = (
                    f"the installed helper ({have.stdout.strip()}) is newer than "
                    f"{plan.version}; `spark-pulse install-helper --force` "
                    "replaces it"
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

        for step in plan.install_steps(root_stage):
            await root(step)

        targets = _stat_targets(plan)
        seen = await session.run(
            "stat -L -c '%a %u' -- " + " ".join(shlex.quote(p) for p in targets)
        )
        problems = unsafe_paths(plan, _parse_stat(targets, seen.stdout))
        if problems:
            try:
                await root(plan.deactivate_step())
            except Exception:  # best effort: nothing was enabled by us yet
                pass
            raise HelperUnsafe("; ".join(problems[:3]))

        for step in plan.activate_steps():
            await root(step)
    except SudoDeclined as exc:
        result.update(status="skipped", reason=f"root was declined: {exc.reason}")
        return result
    except Exception as exc:  # an install that breaks never breaks onboarding
        result.update(status="failed", reason=str(exc) or type(exc).__name__)
        return result
    finally:
        await _cleanup(session, runner, plan, staging, root_stage)
    result.update(status="installed", reason="")
    return result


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


async def _read(session: Any, path: str) -> str | None:
    got = await session.run(f"cat {shlex.quote(path)}")
    return got.stdout if got.ok else None


# ── The control node: lines a human runs ─────────────────────────────────────


def render_script(plan: HelperPlan, stage: str) -> list[str]:
    """The install as shell lines: ``stage`` holds the staged files (the login
    user's own directory), and root copies, verifies and installs from a
    directory of its own, checks, and only then enables."""
    marker = "@STAGE@"

    def line(step: Step) -> str:
        return "sudo " + step.command.replace(marker, '"$STAGE"')

    lines = [f"STAGE=$(sudo mktemp -d {shlex.quote(ROOT_STAGE_TEMPLATE)})"]
    for name in plan.staged:
        lines.append(
            "sudo install -m 0600 -o root -g root "
            f"{shlex.quote(f'{stage}/{name}')} \"$STAGE/{name}\""
        )
    for name, digest in plan.digests.items():
        lines.append(f'echo "{digest}  $STAGE/{name}" | sudo sha256sum -c -')
    lines += [line(s) for s in plan.install_steps(marker)]
    for path in plan.checked_paths():
        quoted = shlex.quote(path)
        lines.append(
            f'[ "$(stat -L -c %u {quoted})" = 0 ] && '
            f"[ $(( 0$(stat -L -c %a {quoted}) & 022 )) -eq 0 ] || "
            f'{{ echo "unsafe: {path}"; exit 1; }}'
        )
    lines += [line(s) for s in plan.activate_steps()]
    lines.append('sudo rm -rf "$STAGE"')
    return lines


def stage_files(plan: HelperPlan, stage: str) -> None:
    """Write the plan's files into ``stage`` (the login user's own directory)."""
    os.makedirs(stage, mode=0o700, exist_ok=True)
    for name, data in plan.staged.items():
        path = os.path.join(stage, name)
        with open(path, "wb") as fh:
            fh.write(data)
        os.chmod(path, 0o600)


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


def _stat_local(path: str) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_mode & 0o7777, info.st_uid


def apply_locally(
    plan: HelperPlan,
    stage: str,
    *,
    force: bool = False,
    run: Callable[..., Any] | None = None,
) -> str:
    """Stage the files, and run the same steps as :func:`install_over_session`
    under ``sudo``: root's own staging directory, a digest check there, the
    install, the safety check, and only then enabling.

    Returns ``installed`` or ``unchanged``. Refuses a downgrade unless
    ``force`` (:class:`HelperDowngrade`); ``force`` also reinstalls an
    identical helper, with no signature check of any kind (root-initiated:
    the compromise-recovery path, #302 and #297). A version that cannot be
    read is unknown, never a refusal.
    """
    run = run or subprocess.run

    def sudo(argv: tuple[str, ...] | list[str], *, capture: bool = False) -> str:
        done = run(
            ["sudo", *argv],
            check=True,
            **({"capture_output": True, "text": True} if capture else {}),
        )
        return str(getattr(done, "stdout", "") or "") if capture else ""

    link = installed_link()
    units = {n: _read_local(f"{UNIT_DIR}/{n}") for n in plan.units}
    if not force and _unchanged(plan, link, _read_local(CONFIG_PATH), units):
        return "unchanged"
    if not force and link:
        try:
            have = run(
                [bootstrap.HELPER_BINARY, "--version"], capture_output=True, text=True
            )
            line = have.stdout if have.returncode == 0 else ""
        except OSError:
            line = ""
        if refuses_downgrade(line, plan.version):
            raise HelperDowngrade(
                f"the installed helper ({line.strip()}) is newer than "
                f"{plan.version}; pass --force to replace it"
            )
    stage_files(plan, stage)
    root_stage = sudo(["mktemp", "-d", ROOT_STAGE_TEMPLATE], capture=True).strip()
    if not root_stage.startswith("/"):
        raise BootstrapError("mktemp did not name a staging directory")
    try:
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
        for step in plan.install_steps(root_stage):
            sudo(step.argv)
        problems = unsafe_paths(plan, {p: _stat_local(p) for p in _stat_targets(plan)})
        if problems:
            raise HelperUnsafe("; ".join(problems[:3]))
        for step in plan.activate_steps():
            sudo(step.argv)
    finally:
        try:
            sudo(["rm", "-rf", root_stage])
        except Exception:
            pass
    return "installed"
