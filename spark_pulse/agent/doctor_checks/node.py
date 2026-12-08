"""The checks every node answers through its own agent.

Each is what ``doctor._check_host`` used to do over SSH — the same commands,
the same verdicts, the same words — split into the question and the reading of
the answer. Which scope the agent's unit lives in is not known without a login,
so the unit and linger checks ask both and read the one that is active.
"""

from __future__ import annotations

import re
import time
from types import SimpleNamespace
from typing import Sequence

from spark_pulse.agent import agent_render
from spark_pulse.agent.bootstrap import SUDOERS_DROPINS, UNIT_NAME, paths_for

from spark_pulse.agent.doctor_checks.model import (
    CLOCK_SKEW_SECONDS,
    FIXABLE,
    LOW_DISK_BYTES,
    NEEDS_HUMAN,
    Check,
    CheckContext,
    Finding,
    Outcome,
)

#: The agent's own unit, and where its identity lives in each scope: asked of
#: ``bootstrap.paths_for`` rather than restated, so the disk check looks at the
#: filesystem the installer actually used. ``$HOME`` is left for the node's
#: shell to expand.
UNIT = UNIT_NAME
_HOME = SimpleNamespace(home="$HOME", user="", uid=0)
USER_IDENTITY_DIR = paths_for("user", _HOME).identity_dir
SYSTEM_IDENTITY_DIR = paths_for("system", _HOME).identity_dir

_BUILDKIT_INVALID_DATABASE = re.compile(
    r"initializing buildkit.{0,200}invalid database", re.IGNORECASE | re.DOTALL
)

#: Moving the corrupt database aside is the fix journalctl points to for this
#: signature: buildkit rebuilds it from nothing on the next start, at the cost
#: of the build cache alone — nothing a running deployment holds.
BUILDKIT_INVALID_DATABASE_REMEDY = (
    "move /var/lib/docker/buildkit aside and restart docker "
    "(only build cache is lost)"
)


def _first(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0].strip() if lines else ""


def _scope_of(outputs: Sequence[Outcome]) -> str:
    """``user`` or ``system`` by which manager says the unit is active, else
    the one that knows the unit at all, else ``user`` (the default install)."""
    if _first(outputs[0].stdout) == "active":
        return "user"
    if _first(outputs[2].stdout) == "active":
        return "system"
    if outputs[3].ok and not outputs[1].ok:
        return "system"
    return "user"


def evaluate_unit(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    scope = _scope_of(outputs)
    offset = 0 if scope == "user" else 2
    active_out, enabled_out = outputs[offset], outputs[offset + 1]
    if _first(active_out.stdout) == "active" and enabled_out.ok:
        return Finding("unit", "ok", f"{UNIT} is active and enabled")
    systemctl = "systemctl --user" if scope == "user" else "systemctl"
    return Finding(
        "unit",
        "broken",
        f"{UNIT} is {_first(active_out.stdout) or 'not installed'} and "
        f"{_first(enabled_out.stdout) or 'not enabled'}",
        verdict=FIXABLE,
        remedy=f"{systemctl} enable --now {UNIT}",
    )


def evaluate_linger(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    user_unit, system_unit, who, linger = outputs
    if _first(system_unit.stdout) == "active" and _first(user_unit.stdout) != "active":
        return Finding("linger", "ok", "a system unit does not depend on lingering")
    user = _first(who.stdout) or "the agent's user"
    state = linger.stdout.strip().partition("=")[2].strip()
    if linger.ok and state == "yes":
        return Finding("linger", "ok", f"lingering is on for {user}")
    if not (linger.ok and state in ("yes", "no")):
        return Finding(
            "linger",
            "unknown",
            f"could not read lingering for {user}: "
            f"{linger.message or 'loginctl did not answer'}",
        )
    return Finding(
        "linger",
        "broken",
        f"lingering is off for {user}, so the agent stops when "
        "they log out and does not start at boot — the fault that "
        "reads as 'it works until I close my laptop'",
        verdict=FIXABLE,
        remedy=f"loginctl enable-linger {user}",
    )


def evaluate_docker_socket(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    version, state, journal, who, groups, account = outputs
    user = _first(who.stdout) or "the agent's user"
    if version.ok and version.stdout.strip():
        return Finding(
            "docker-socket",
            "ok",
            f"reachable as {user} (docker {_first(version.stdout)})",
        )
    problem = (version.stderr or version.stdout).strip()
    if "cannot connect to the docker daemon" in problem.lower():
        unit_state = _first(state.stdout) or _first(state.stderr) or "unknown"
        detail = (
            "the Docker daemon is not answering on this node: "
            f"{problem[:160]}; systemctl reports docker.service is {unit_state}"
        )
        tail = (journal.stdout or "").strip()
        last_line = next(
            (line for line in reversed(tail.splitlines()) if line.strip()), ""
        )
        if journal.ok and last_line:
            detail += f"; journalctl's last line: {last_line.strip()[:200]}"
        else:
            tail = ""
            note = (journal.stderr or journal.stdout or "").strip()
            if "permission" in note.lower() or "denied" in note.lower():
                detail += f"; could not read the docker journal: {note[:160]}"
            elif note:
                detail += f"; journalctl reported: {note[:160]}"
            else:
                detail += "; journalctl -u docker returned nothing"
        if _BUILDKIT_INVALID_DATABASE.search(tail):
            return Finding(
                "docker-socket",
                "broken",
                detail,
                verdict=FIXABLE,
                remedy=BUILDKIT_INVALID_DATABASE_REMEDY,
            )
        return Finding(
            "docker-socket",
            "broken",
            detail,
            verdict=NEEDS_HUMAN,
            remedy="the daemon itself is down; restarting it from here would "
            "kill whatever it is still running",
        )
    in_group = "docker" in groups.stdout.split()
    if not in_group and "docker" in account.stdout.split():
        # Added to the group since the agent started: the account has it, the
        # running manager (and so the agent) does not.
        return Finding(
            "docker-socket",
            "broken",
            f"{user} was added to the docker group, but the agent has not been "
            "restarted since, so it still runs without it: "
            f"{problem[:160]}",
            verdict=FIXABLE,
            remedy="restart this user's systemd manager "
            "(systemctl restart user@<uid>.service) so the agent picks the "
            "group up",
        )
    return Finding(
        "docker-socket",
        "broken",
        f"{user} cannot reach the Docker socket: {problem[:160]}"
        + ("" if in_group else f"; {user} is not in the docker group"),
        verdict=FIXABLE,
        remedy=f"usermod -aG docker {user}, then restart this user's "
        "systemd manager — a group added now is not in the current login",
    )


def free_bytes(df_output: str) -> int | None:
    """``df -Pk``'s available column, in bytes. POSIX output is one line."""
    lines = [line for line in df_output.splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    fields = lines[-1].split()
    try:
        return int(fields[3]) * 1024
    except (IndexError, ValueError):
        return None


def evaluate_disk(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    free = free_bytes(outputs[0].stdout)
    if free is None:
        return Finding("disk", "unknown", "df did not answer")
    if free < LOW_DISK_BYTES:
        return Finding(
            "disk",
            "warn",
            f"{free // (1024 ** 3)} GiB free where the agent lives; an image "
            "pull will fail long before the agent notices",
            verdict=NEEDS_HUMAN,
            remedy="free space on that machine; the doctor does not delete "
            "anybody's data",
        )
    return Finding("disk", "ok", f"{free // (1024 ** 3)} GiB free")


def evaluate_clock(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    out = outputs[0]
    if not (out.ok and out.stdout.strip().isdigit()):
        return Finding("clock", "unknown", "date did not answer")
    skew = float(out.stdout.strip()) - ctx.now
    if abs(skew) > CLOCK_SKEW_SECONDS:
        return Finding(
            "clock",
            "broken",
            f"the node's clock is {int(skew)}s from the control plane's. "
            "Certificates are backdated five minutes for exactly this "
            "reason, and this is past that",
            verdict=NEEDS_HUMAN,
            remedy="fix time sync on that machine; setting another "
            "machine's clock is not a repair",
        )
    return Finding("clock", "ok", f"within {int(abs(skew))}s")


#: What ``sudo -n -l`` reports when the agent cannot use sudo at all, however
#: the policy reads: the unit's ``NoNewPrivileges`` flag, or a sandbox whose
#: user namespace makes ``/etc/sudo.conf`` read as owned by nobody.
_SUDO_BLOCKED = ("no new privileges", "must be owned by uid 0")

#: The one command in the catalogue that names ``sudo``. ``-l`` only lists the
#: policy, so it changes nothing, and it is asked from the agent's own context
#: (``RunHostProbe`` runs as the agent's user inside its unit), which is the
#: only place "can this agent use its drop-ins" can be answered.
SUDO_LIST_COMMAND = "sudo -n -l"


_AGENT_RENDERED: dict[str, tuple[str, ...]] | None = None
#: The Python fallback, kept for a while too: asking for it again on every
#: diagnosis only to find there is still no agent to run is the same cost.
_FALLBACK_TTL = 300.0
_FALLBACK_RENDERED: tuple[float, dict[str, tuple[str, ...]]] | None = None


def expected_sudoers_commands() -> dict[str, tuple[str, ...]]:
    """The literal commands each agent drop-in grants, by drop-in name, as the
    shipped agent renders them (``spark-pulse-agent render sudoers``, #359). Read
    off the rendered text rather than restated, so a command added to the
    agent's renderer is checked. A machine with no agent it can run falls back
    to the SSH install's renderer, which the SSH install still writes through
    (until #360), so the two cannot disagree."""
    global _AGENT_RENDERED, _FALLBACK_RENDERED
    if _AGENT_RENDERED is not None:
        return _AGENT_RENDERED
    if (
        _FALLBACK_RENDERED is not None
        and time.monotonic() - _FALLBACK_RENDERED[0] < _FALLBACK_TTL
    ):
        return _FALLBACK_RENDERED[1]
    expected: dict[str, tuple[str, ...]] = {}
    from_agent = True
    for dropin in SUDOERS_DROPINS:
        commands: list[str] = []
        text = agent_render.sudoers(dropin.name, "agent")
        if text is None:
            from_agent = False
            text = dropin.render("agent")
        for line in text.splitlines():
            if "NOPASSWD:" in line and not line.lstrip().startswith("#"):
                spec = line.split("NOPASSWD:", 1)[1]
                commands += [c.strip() for c in spec.split(", ") if c.strip()]
        expected[dropin.name] = tuple(commands)
    # What the agent rendered is kept for good; the fallback only for five
    # minutes, so a binary installed later is still picked up.
    if from_agent:
        _AGENT_RENDERED = expected
    else:
        _FALLBACK_RENDERED = (time.monotonic(), expected)
    return expected


def _listed_commands(text: str) -> set[str]:
    """Every command a ``sudo -l`` listing grants without a password."""
    listed: set[str] = set()
    # sudo wraps a long command list onto indented continuation lines, usually
    # after a comma: an entry starts at a "(runas)" and runs until the next.
    entries: list[str] = []
    for line in text.splitlines():
        if re.match(r"\s+\(.*\)\s", line) or not entries or not line.startswith(" "):
            entries.append(line.strip())
        else:
            entries[-1] += " " + line.strip()
    for entry in entries:
        if "NOPASSWD:" in entry:
            spec = entry.split("NOPASSWD:", 1)[1]
            # Split on the comma between commands, so a trailing one (a wrap
            # that ended a line on it) leaves no empty or comma-tailed entry.
            listed |= {
                " ".join(c.split()) for c in re.split(r",\s+|,$", spec) if c.strip()
            }
    return listed


#: The helper capability that does a drop-in's job, by drop-in name. ``tuning``
#: has none yet, so it stays a gap until the tuning actions move onto the helper.
HELPER_SERVES = {
    "nmcli": "action.configure_fabric_port",
    "memory": "action.write_kernel_knobs",
}


def evaluate_agent_privilege(outputs: Sequence[Outcome], ctx: CheckContext) -> Finding:
    """Whether the agent can use the three sudoers drop-ins it was given.

    Four states: ``ok``; ``partial`` (names the drop-ins that are missing);
    ``sudo-blocked`` (sudo itself refuses in the agent's context, which no
    drop-in can fix); ``absent`` (none of them). A drop-in that is on disk and
    cannot be used reads as blocked, never as present: that is the failure this
    exists to see.
    """
    out = outputs[0]
    text = f"{out.stdout}\n{out.stderr}"
    # An agent that runs as root needs no sudo for anything: it is the user the
    # drop-ins exist to stand in for. ``sudo -l`` names the user it listed, and
    # a plain ``(ALL...) ALL`` entry is how it grants root everything.
    if re.search(r"^User root may run", text, re.M) and re.search(
        r"\)\s+ALL\s*$", text, re.M
    ):
        return Finding(
            "agent-privilege",
            "ok",
            "the agent runs as root: it needs no sudoers drop-ins",
        )
    if any(marker in text.lower() for marker in _SUDO_BLOCKED):
        return Finding(
            "agent-privilege",
            "broken",
            "sudo is blocked in the agent's context: it refuses to run as root "
            "(the unit's NoNewPrivileges, or a sandbox user namespace), so no "
            "drop-in can be used. Compaction, the fabric and node clean-ups "
            "are unavailable",
            verdict=NEEDS_HUMAN,
            remedy=(
                "run: sudo spark-pulse install"
                if ctx.control_node
                else "reinstall the agent so its unit runs without that sandbox"
            ),
        )
    listed = _listed_commands(text)
    expected = expected_sudoers_commands()
    # ``NOPASSWD: ALL`` (a login with unrestricted sudo) grants every command.
    missing = (
        []
        if "ALL" in listed
        else [
            name for name, commands in expected.items() if not set(commands) <= listed
        ]
    )
    if not missing:
        return Finding(
            "agent-privilege",
            "ok",
            "the agent can use all three sudoers drop-ins ("
            + ", ".join(expected)
            + ")",
        )
    # A job the running, current helper already serves is not a gap.
    served = [
        name for name in missing if HELPER_SERVES.get(name) in ctx.helper_capabilities
    ]
    originally_missing = missing
    missing = [name for name in missing if name not in served]
    if not missing:
        return Finding(
            "agent-privilege",
            "ok",
            f"the sudoers drop-ins {', '.join(served)} are absent, and the helper "
            "serves their jobs (the drop-ins are only a fallback)",
        )
    features = {d.name: d.feature for d in SUDOERS_DROPINS}
    lost = ", ".join(features[name] for name in missing)
    # The state is the drop-ins' own; the helper only changes what is lost.
    state = "partial" if len(originally_missing) < len(expected) else "absent"
    detail = (
        f"the agent's sudoers drop-ins are {state}: missing "
        f"{', '.join(missing)}; without them it cannot do without a password: {lost}"
    )
    if served:
        detail = (
            f"the agent's sudoers drop-ins are {state}; the helper serves "
            f"{', '.join(served)}; missing: {', '.join(missing)}; without them it "
            f"cannot do without a password: {lost}"
        )
    if ctx.control_node:
        return Finding(
            "agent-privilege",
            "warn",
            detail,
            verdict=NEEDS_HUMAN,
            remedy="run: sudo spark-pulse install",
        )
    return Finding(
        "agent-privilege",
        "warn",
        detail,
        verdict=FIXABLE,
        remedy="write the drop-ins again: treat this finding over SSH with sudo, "
        "or reinstall the agent from the Cluster page",
    )


NODE_CHECKS: tuple[Check, ...] = (
    Check(
        "unit",
        "agent",
        "light",
        (
            f"systemctl --user is-active {UNIT}",
            f"systemctl --user is-enabled {UNIT}",
            f"systemctl is-active {UNIT}",
            f"systemctl is-enabled {UNIT}",
        ),
        evaluate_unit,
        applies=lambda ctx: not ctx.control_node,
    ),
    Check(
        "linger",
        "agent",
        "light",
        (
            f"systemctl --user is-active {UNIT}",
            f"systemctl is-active {UNIT}",
            "id -un",
            'loginctl show-user "$(id -un)" -p Linger',
        ),
        evaluate_linger,
        applies=lambda ctx: not ctx.control_node,
    ),
    Check(
        "docker-socket",
        "runtime",
        "light",
        (
            "docker version --format '{{.Server.Version}}'",
            "systemctl is-active docker",
            "journalctl -u docker --no-pager -n 20",
            "id -un",
            "id -nG",
            'id -nG "$(id -un)"',
        ),
        evaluate_docker_socket,
        # The runtime check covers the control node's daemon, and Podman has
        # no docker socket to look at.
        applies=lambda ctx: ctx.runtime != "podman" and not ctx.control_node,
    ),
    Check(
        "disk",
        "host",
        "light",
        (
            f'df -Pk "{USER_IDENTITY_DIR}" 2>/dev/null '
            f'|| df -Pk "{SYSTEM_IDENTITY_DIR}" 2>/dev/null '
            '|| df -Pk "$HOME"',
        ),
        evaluate_disk,
    ),
    Check("clock", "host", "light", ("date +%s",), evaluate_clock),
    Check(
        "agent-privilege",
        "agent",
        "full",
        (SUDO_LIST_COMMAND,),
        evaluate_agent_privilege,
        # Only the agent's own context can say whether it can use sudo; a login
        # as the same user is another context.
        agent_only=True,
    ),
)
