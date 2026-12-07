"""Installing the privileged helper's two root services (#250).

The helper runs as root, so it is installed the way the agent is not: the agent
is the operator's and ``InstallBundle`` writes into a tree that operator owns,
while a root service must never execute a binary the operator's account can
replace. Everything this module puts down is therefore root-owned, and the one
thing it hands to the agent user is the staging directory the signed update
(#302) will use.

**One plan, two executors.** :func:`plan_install` is pure: from the binary, the
agent user and the version it renders every file and every command. A peer runs
it over the bootstrap SSH session through the installer's privilege runner
(:func:`install_over_session`, called by ``bootstrap._install_over``); the
control node is never reached over SSH, so ``spark-pulse install-helper`` prints
the same commands as ``sudo`` lines and, with ``--apply``, runs them
(:func:`render_script`, :func:`apply_locally`). The binary lands at
``<HELPER_BINARY>-<sha12>`` and ``HELPER_BINARY`` (the path the units'
``ExecStart=`` names) is a symlink to it, in a directory only root can write.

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
    "STAGE_DIR",
    "Step",
    "UNIT_DIR",
    "apply_locally",
    "install_over_session",
    "parse_version",
    "plan_install",
    "refuses_downgrade",
    "render_script",
]

CONFIG_PATH = "/etc/spark-pulse/helper.toml"
UNIT_DIR = "/etc/systemd/system"
#: Owned by the agent user, mode 0700: where #302 stages a candidate helper.
STAGE_DIR = "/var/lib/spark-pulse/helper-stage"
STATE_DIR = "/var/lib/spark-pulse"


class HelperDowngrade(BootstrapError):
    """The installed helper is newer than the one on offer; ``--force`` overrides."""


@dataclass(frozen=True)
class Step:
    """One command run as root, and why."""

    why: str
    argv: tuple[str, ...]
    #: Only when the helper binary was replaced (a restart of a running unit).
    only_if_replaced: bool = False

    @property
    def command(self) -> str:
        return shlex.join(self.argv)


@dataclass(frozen=True)
class HelperPlan:
    """Everything an install writes. ``staged`` maps a staged file name to its
    bytes; each ``install`` step reads ``<stage>/<name>``."""

    user: str
    group: str
    uid: int
    version: str
    sha256: str
    versioned_path: str
    staged: dict[str, bytes]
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

    def steps(self, stage: str) -> list[Step]:
        """The commands, in order, with sources under ``stage`` (the staging
        directory the files in :attr:`staged` were put in)."""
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
            Step(
                "enable and start the helper sockets",
                ("systemctl", "enable", "--now", *self.sockets),
            ),
            Step(
                "restart the helper onto the new binary",
                ("systemctl", "try-restart", *self.services),
                only_if_replaced=True,
            ),
        ]
        return steps

    def root_owned_paths(self) -> list[str]:
        return [
            bootstrap.HELPER_BINARY,
            self.versioned_path,
            CONFIG_PATH,
            *(f"{UNIT_DIR}/{n}" for n in sorted(self.units)),
        ]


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
    is_root_login: bool,
    force: bool = False,
) -> dict[str, Any]:
    """Run ``plan`` on a peer as root through ``runner``; report, never raise.

    Returns ``{"status": installed|unchanged|skipped|failed, "reason", "steps",
    "version", "sha256"}``. A node that cannot reach root is ``skipped`` with
    why; an install that began and broke is ``failed``; neither stops the
    onboarding that called it.
    """
    from spark_pulse.agent.bootstrap_probe import SudoDeclined

    result: dict[str, Any] = {
        "status": "skipped",
        "reason": "",
        "version": plan.version,
        "sha256": plan.sha256,
        "steps": [],
    }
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
        have = await session.run(f"{shlex.quote(bootstrap.HELPER_BINARY)} --version")
        if have.ok and refuses_downgrade(have.stdout, plan.version):
            result["reason"] = (
                f"the installed helper ({have.stdout.strip()}) is newer than "
                f"{plan.version}; `spark-pulse install-helper --force` replaces it"
            )
            return result

    replaced = force or link != PurePosixPath(plan.versioned_path).name
    try:
        for name, data in plan.staged.items():
            await session.upload(data, f"{staging}/{name}", mode=0o600)
        for step in plan.steps(staging):
            if step.only_if_replaced and not replaced:
                continue
            done = await runner.run(step.command, why=step.why, timeout=120)
            if not done.ok:
                raise BootstrapError(
                    f"{step.why}: {(done.stderr or done.stdout).strip()[:300]}"
                )
            result["steps"].append(step.why)
        await _post_check(session, plan, is_root_login=is_root_login)
    except SudoDeclined as exc:
        result.update(status="skipped", reason=f"root was declined: {exc.reason}")
        return result
    except BootstrapError as exc:
        result.update(status="failed", reason=str(exc))
        return result
    finally:
        for name in plan.staged:
            await session.run(f"rm -f {shlex.quote(f'{staging}/{name}')}")
    result.update(status="installed", reason="")
    return result


async def _read(session: Any, path: str) -> str | None:
    got = await session.run(f"cat {shlex.quote(path)}")
    return got.stdout if got.ok else None


async def _post_check(session: Any, plan: HelperPlan, *, is_root_login: bool) -> None:
    """What the operator's account must *not* be able to do, asserted."""
    if not is_root_login:
        for path in plan.root_owned_paths() + [str(PurePosixPath(CONFIG_PATH).parent)]:
            writable = await session.run(f"test -w {shlex.quote(path)}")
            if writable.ok:
                raise BootstrapError(
                    f"{path} is writable by {plan.user}; a root service must not "
                    "execute what the agent's account can change"
                )
    mode = await session.run(f"stat -c %a {shlex.quote(STAGE_DIR)}")
    if not mode.ok or mode.stdout.strip() != "700":
        raise BootstrapError(f"{STAGE_DIR} is not mode 0700 after the install")


# ── The control node: lines a human runs ─────────────────────────────────────


def render_script(plan: HelperPlan, stage: str, *, replaced: bool = True) -> list[str]:
    """The install as ``sudo`` lines, sources under ``stage``."""
    return [
        "sudo " + step.command
        for step in plan.steps(stage)
        if replaced or not step.only_if_replaced
    ]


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


def apply_locally(
    plan: HelperPlan,
    stage: str,
    *,
    force: bool = False,
    run: Callable[..., Any] | None = None,
) -> str:
    """Stage the files and run :func:`render_script` under ``sudo``.

    Returns ``installed`` or ``unchanged``. Refuses a downgrade unless
    ``force`` (:class:`HelperDowngrade`); ``force`` also reinstalls an
    identical helper, with no signature check of any kind (root-initiated:
    the compromise-recovery path, #302 and #297).
    """
    run = run or subprocess.run
    link = installed_link()
    units = {n: _read_local(f"{UNIT_DIR}/{n}") for n in plan.units}
    if not force and _unchanged(plan, link, _read_local(CONFIG_PATH), units):
        return "unchanged"
    if not force and link:
        have = run(
            [bootstrap.HELPER_BINARY, "--version"], capture_output=True, text=True
        )
        if have.returncode == 0 and refuses_downgrade(have.stdout, plan.version):
            raise HelperDowngrade(
                f"the installed helper ({have.stdout.strip()}) is newer than "
                f"{plan.version}; pass --force to replace it"
            )
    stage_files(plan, stage)
    replaced = force or link != PurePosixPath(plan.versioned_path).name
    for step in plan.steps(stage):
        if step.only_if_replaced and not replaced:
            continue
        run(["sudo", *step.argv], check=True)
    return "installed"
