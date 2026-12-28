"""The checks every node answers through its own agent.

Each is what ``doctor._check_host`` used to do over SSH — the same verdicts, the
same words — split into the question (an agent read, :mod:`spark_pulse.agent.
diagnosis`) and the wording of the typed answer. Which scope the agent's unit
lives in is not known without a login, so the unit and linger reads take both
and the finding reads the one that is active.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from spark_pulse.agent.bootstrap import SUDOERS_DROPINS, UNIT_NAME, paths_for
from spark_pulse.agent.bootstrap_probe import NodeCapabilities
from spark_pulse.agent.doctor_checks.model import (
    CLOCK_SKEW_SECONDS,
    EVERY_SYSTEM,
    FIXABLE,
    LOW_DISK_BYTES,
    NEEDS_HUMAN,
    Check,
    CheckContext,
    Finding,
    Reads,
)

#: The agent's own unit, and where its identity lives in each scope: asked of
#: ``bootstrap.paths_for`` rather than restated, so the disk check looks at the
#: filesystem the installer actually used. ``~`` is the agent's own home,
#: expanded on the node.
UNIT = UNIT_NAME
_HOME = NodeCapabilities(home="~", uid=0)
USER_IDENTITY_DIR = paths_for("user", _HOME).identity_dir
SYSTEM_IDENTITY_DIR = paths_for("system", _HOME).identity_dir

_BUILDKIT_INVALID_DATABASE = re.compile(
    r"initializing buildkit.{0,200}invalid database", re.IGNORECASE | re.DOTALL
)

#: Moving the corrupt database aside is the fix journalctl points to for this
#: signature: buildkit rebuilds it from nothing on the next start, at the cost
#: of the build cache alone — nothing a running deployment holds.
#: The remedy of a daemon that is down for no reason the doctor recognises: the
#: finding the ``restart-docker`` row answers (#307).
DAEMON_DOWN_REMEDY = (
    "the daemon itself is down; restarting it from here would "
    "kill whatever it is still running"
)
BUILDKIT_INVALID_DATABASE_REMEDY = (
    "move /var/lib/docker/buildkit aside and restart docker "
    "(only build cache is lost)"
)


def _scope_of(reads: Reads) -> str:
    """``user`` or ``system`` by which manager says the unit is active, else
    the one that knows the unit at all, else ``user`` (the default install)."""
    if reads.text("user_active") == "active":
        return "user"
    if reads.text("system_active") == "active":
        return "system"
    if reads.flag("system_enabled_ok") and not reads.flag("user_enabled_ok"):
        return "system"
    return "user"


def evaluate_unit(reads: Reads, ctx: CheckContext) -> Finding:
    if job := reads.text("launchd_job"):
        # A Mac's agent answers for its launchd job, not for a systemd unit.
        if reads.flag("launchd_running"):
            return Finding("unit", "ok", f"{job} is running")
        return Finding(
            "unit",
            "broken",
            f"{job} is not loaded in launchd, so nothing restarts this agent",
            verdict=FIXABLE,
            remedy="load the job again",
        )
    scope = _scope_of(reads)
    active = reads.text(f"{scope}_active")
    enabled = reads.text(f"{scope}_enabled")
    if active == "active" and reads.flag(f"{scope}_enabled_ok"):
        return Finding("unit", "ok", f"{UNIT} is active and enabled")
    systemctl = "systemctl --user" if scope == "user" else "systemctl"
    return Finding(
        "unit",
        "broken",
        f"{UNIT} is {active or 'not installed'} and {enabled or 'not enabled'}",
        verdict=FIXABLE,
        remedy=f"{systemctl} enable --now {UNIT}",
    )


def evaluate_linger(reads: Reads, ctx: CheckContext) -> Finding:
    if (
        reads.text("system_active") == "active"
        and reads.text("user_active") != "active"
    ):
        return Finding("linger", "ok", "a system unit does not depend on lingering")
    user = reads.text("user") or "the agent's user"
    state = reads.text("linger")
    if reads.flag("linger_ok") and state == "yes":
        return Finding("linger", "ok", f"lingering is on for {user}")
    if not (reads.flag("linger_ok") and state in ("yes", "no")):
        return Finding(
            "linger",
            "unknown",
            f"could not read lingering for {user}: "
            f"{reads.text('linger_message') or 'loginctl did not answer'}",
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


def evaluate_docker_socket(reads: Reads, ctx: CheckContext) -> Finding:
    user = reads.text("user") or "the agent's user"
    if reads.flag("version_ok"):
        return Finding(
            "docker-socket",
            "ok",
            f"reachable as {user} (docker {reads.text('version')})",
        )
    problem = reads.text("problem")
    if "cannot connect to the docker daemon" in problem.lower():
        unit_state = reads.text("unit_state") or "unknown"
        detail = (
            "the Docker daemon is not answering on this node: "
            f"{problem[:160]}; systemctl reports docker.service is {unit_state}"
        )
        tail = reads.text("journal").strip()
        last_line = next(
            (line for line in reversed(tail.splitlines()) if line.strip()), ""
        )
        if reads.flag("journal_ok") and last_line:
            detail += f"; journalctl's last line: {last_line.strip()[:200]}"
        else:
            tail = ""
            note = reads.text("journal_problem").strip()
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
            remedy=DAEMON_DOWN_REMEDY,
        )
    in_group = "docker" in reads.listing("groups")
    if not in_group and not reads.flag("account_groups_read"):
        return Finding(
            "docker-socket",
            "unknown",
            f"{user} cannot reach the Docker socket: {problem[:160]}; the "
            "account's groups could not be read, so whether it is in the docker "
            "group is unknown",
        )
    if not in_group and "docker" in reads.listing("account_groups"):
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


def evaluate_disk(reads: Reads, ctx: CheckContext) -> Finding:
    free = reads.get("free_bytes")
    if not isinstance(free, int):
        return Finding("disk", "unknown", "the agent could not measure free space")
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


def evaluate_clock(reads: Reads, ctx: CheckContext) -> Finding:
    millis = reads.get("epoch_ms")
    seconds = reads.get("epoch_seconds")
    if isinstance(millis, int):
        reported = millis / 1000.0
    elif isinstance(seconds, int):
        reported = float(seconds)
    else:
        return Finding("clock", "unknown", "the node did not report its clock")
    skew = reported - ctx.now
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


#: The helper capability that does a drop-in's job, by drop-in name. ``tuning``
#: has none yet, so it stays a gap until the tuning actions move onto the helper.
HELPER_SERVES = {
    "nmcli": "action.configure_fabric_port",
    "memory": "action.write_kernel_knobs",
}


def dropins_line(kinds: Iterable[str] | None = None) -> str:
    """The command that writes the drop-ins again on this machine, and
    nothing else: the shipped agent's ``install --sudoers-only``, by full path.
    ``kinds`` names the ones to write (the default is all three): a drop-in this
    machine's sudo cannot take is left out.

    ``sudo spark-pulse install`` reinstalls the service; it binds loopback
    unless told otherwise, and an install in its own Python environment has no
    ``spark-pulse`` on sudo's path at all. The agent asks for the sudo
    password itself, so the line has no ``sudo`` in front.
    """
    from spark_pulse.agent import bundle

    kinds = ",".join(kinds if kinds is not None else (d.name for d in SUDOERS_DROPINS))
    target = bundle.host_target()
    try:
        binary = str(bundle.agent_binary(target))
    except bundle.MissingAgentBinary:
        binary = f"spark-pulse-agent-{target}"
    return f"{binary} install --sudoers-only --sudoers {kinds}"


#: How a remedy for the control node's drop-ins starts; the repair row reads
#: the command after it.
DROPINS_REMEDY = "run on this machine, as yourself (it asks for the sudo password): "


def evaluate_agent_privilege(reads: Reads, ctx: CheckContext) -> Finding:
    """Whether the agent can use the three sudoers drop-ins it was given.

    The agent compares ``sudo -n -l`` with the drop-ins its own renderer writes
    (``spark-pulse-agent render sudoers``, #359) and answers which are missing;
    this words it. Four states: ``ok``; ``partial``
    (names the drop-ins that are missing); ``sudo-blocked`` (sudo itself refuses
    in the agent's context, which no drop-in can fix); ``absent`` (none of
    them). A drop-in that is on disk and cannot be used reads as blocked, never
    as present: that is the failure this exists to see.
    """
    # An agent that runs as root needs no sudo for anything: it is the user the
    # drop-ins exist to stand in for.
    if reads.flag("is_root"):
        return Finding(
            "agent-privilege",
            "ok",
            "the agent runs as root: it needs no sudoers drop-ins",
        )
    if reads.flag("blocked"):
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
    dropins = reads.listing("dropins") or tuple(d.name for d in SUDOERS_DROPINS)
    # ``NOPASSWD: ALL`` (a login with unrestricted sudo) grants every command.
    everything = reads.flag("all")
    missing = [] if everything else list(reads.listing("missing"))
    # A sudo that cannot read the nmcli rule (older than 1.9.10, or sudo-rs) gets
    # none written, and a sudo that could not be asked is not judged: neither is
    # missing, because writing the file again would not help. Neither hides what
    # else is missing.
    unsupported = [] if everything else list(reads.listing("unsupported"))
    undetermined = [] if everything else list(reads.listing("undetermined"))
    wide = [n for n in reads.listing("wide") if n in unsupported]

    def helper_has(name: str) -> bool:
        return HELPER_SERVES.get(name) in ctx.helper_capabilities

    # A job the running, current helper already serves is not a gap.
    served = [name for name in missing if helper_has(name)]
    originally_missing = missing
    missing = [name for name in missing if name not in served]
    unsupported_gap = [name for name in unsupported if not helper_has(name)]
    undetermined_gap = [name for name in undetermined if not helper_has(name)]
    if not (missing or unsupported_gap or undetermined_gap):
        if not originally_missing:
            detail = (
                "the agent can use all three sudoers drop-ins ("
                + ", ".join(dropins)
                + ")"
            )
            if unsupported or undetermined:
                detail = "the agent can use the sudoers drop-ins this machine's sudo can take"
        else:
            detail = (
                f"the sudoers drop-ins {', '.join(served)} are absent, and the helper "
                "serves their jobs (the drop-ins are only a fallback)"
            )
        if unsupported:
            detail += f"; the helper serves {', '.join(unsupported)}, which this sudo cannot read"
        if wide:
            detail += "; " + _wide_note(wide)
        return Finding("agent-privilege", "ok", detail)
    features = {d.name: d.feature for d in SUDOERS_DROPINS}
    parts: list[str] = []
    if missing:
        # The state is the drop-ins' own; the helper only changes what is lost.
        lost = ", ".join(features[name] for name in missing)
        state = "partial" if len(originally_missing) < len(dropins) else "absent"
        outdated = [name for name in reads.listing("outdated") if name in missing]
        if outdated and len(outdated) == len(missing):
            state = "out of date"
        text = (
            f"the agent's sudoers drop-ins are {state}: missing "
            f"{', '.join(missing)}; without them it cannot do without a password: {lost}"
        )
        if served:
            text = (
                f"the agent's sudoers drop-ins are {state}; the helper serves "
                f"{', '.join(served)}; missing: {', '.join(missing)}; without them it "
                f"cannot do without a password: {lost}"
            )
        if outdated:
            text += (
                f". {', '.join(outdated)} holds the wide rules an older release wrote, "
                "which this release no longer accepts: write the drop-ins again"
            )
        parts.append(text)
    if unsupported_gap:
        which = "sudo-rs" if reads.flag("sudo_rs") else "older than 1.9.10"
        text = (
            f"this machine's sudo ({which}) cannot read the narrow "
            f"{', '.join(unsupported_gap)} rule, so none is written; without the "
            "helper the fabric is configured by hand"
        )
        if wide:
            text += ". " + _wide_note(wide)
        parts.append(text)
    if undetermined_gap:
        parts.append(
            "could not tell which sudo this machine has (sudo -V gave nothing "
            f"readable), so the {', '.join(undetermined_gap)} rule is not judged and "
            "nothing is offered for it"
        )
    detail = ". ".join(parts)
    # What a repair writes: the drop-ins again, but never one this sudo cannot
    # take or that could not be judged; none at all when nothing is missing.
    kinds = (
        tuple(
            name
            for name in dropins
            if name not in unsupported and name not in undetermined
        )
        if missing
        else ()
    )
    if kinds and ctx.control_node:
        return Finding(
            "agent-privilege",
            "warn",
            detail,
            verdict=NEEDS_HUMAN,
            remedy=DROPINS_REMEDY + dropins_line(kinds),
            dropins=kinds,
        )
    if kinds:
        return Finding(
            "agent-privilege",
            "warn",
            detail,
            verdict=FIXABLE,
            remedy="write the drop-ins again: treat this finding over SSH with sudo, "
            "or reinstall the agent from the Cluster page",
            dropins=kinds,
        )
    remedy = (
        "install the helper, or upgrade to sudo 1.9.10 or later (not sudo-rs) and "
        "write the drop-ins again"
        if unsupported_gap
        else "run `sudo -V` on that machine: until it answers there is nothing to repair"
    )
    return Finding(
        "agent-privilege", "warn", detail, verdict=NEEDS_HUMAN, remedy=remedy
    )


def _wide_note(names: list[str]) -> str:
    """The wide rules an older release wrote are still in place on a sudo that
    cannot read their replacement: say that, and why, and how to remove them."""
    files = {d.name: d.filename for d in SUDOERS_DROPINS}
    paths = " ".join(f"/etc/sudoers.d/{files[name]}" for name in names)
    return (
        f"the older wide {', '.join(names)} rule is still there and still works: it "
        "stays because this sudo cannot read the narrower one, and the helper "
        f"replaces the need for it; once the helper runs, remove it by hand with "
        f"`sudo rm {paths}`"
    )


def _runtime_unknown(ctx: CheckContext) -> bool:
    """The agent could not read the container runtime just now and has none to
    fall back on: a Podman node would be judged as a Docker one."""
    facts = getattr(ctx, "facts", None)
    return not ctx.runtime and bool(getattr(facts, "container_runtime_unknown", ""))


NODE_CHECKS: tuple[Check, ...] = (
    Check(
        "unit",
        "agent",
        "light",
        "unit",
        evaluate_unit,
        applies=lambda ctx: not ctx.control_node,
        systems=EVERY_SYSTEM,
    ),
    Check(
        "linger",
        "agent",
        "light",
        "linger",
        evaluate_linger,
        applies=lambda ctx: not ctx.control_node,
    ),
    Check(
        "docker-socket",
        "runtime",
        "light",
        "docker_socket",
        evaluate_docker_socket,
        # The runtime check covers the control node's daemon, and Podman has
        # no docker socket to look at.
        applies=lambda ctx: ctx.runtime != "podman"
        and not ctx.control_node
        and not _runtime_unknown(ctx),
    ),
    Check("disk", "host", "light", "agent_disk", evaluate_disk, systems=EVERY_SYSTEM),
    Check("clock", "host", "light", "clock", evaluate_clock, systems=EVERY_SYSTEM),
    Check(
        "agent-privilege",
        "agent",
        "full",
        "agent_privilege",
        evaluate_agent_privilege,
    ),
)
