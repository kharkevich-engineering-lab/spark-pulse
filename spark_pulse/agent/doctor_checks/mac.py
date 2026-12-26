"""What only a Mac's doctor looks at (#521), over the agent's ``mac`` read."""

from __future__ import annotations

from spark_pulse.agent.doctor_checks.model import (
    FIXABLE,
    NEEDS_HUMAN,
    Check,
    CheckContext,
    Finding,
    Reads,
)

#: ``kern.memorystatus_vm_pressure_level``.
_NORMAL, _WARNING, _CRITICAL = 1, 2, 4

#: What the ``set-serving-power`` repair does, and the line a person runs. Only
#: ever 0: another number puts a Mac nobody is touching to sleep at once.
SLEEP_REMEDY = "sudo pmset -c sleep 0"


def evaluate_memory_pressure(reads: Reads, ctx: CheckContext) -> Finding:
    """macOS's own verdict on its memory. The share still available is said
    beside it and never judged: a Mac keeps little free on purpose."""
    level = reads.get("pressure_level")
    share = reads.get("available_percent")
    left = f"; {share}% of memory is available" if isinstance(share, int) else ""
    if level == _NORMAL:
        return Finding("memory-pressure", "ok", f"memory pressure is normal{left}")
    if level not in (_WARNING, _CRITICAL):
        return Finding("memory-pressure", "unknown", "macOS did not say its pressure")
    word = "critical" if level == _CRITICAL else "raised"
    return Finding(
        "memory-pressure",
        "broken" if level == _CRITICAL else "warn",
        f"memory pressure is {word}{left}: macOS is compressing or swapping, "
        "and whatever runs here slows down",
        verdict=NEEDS_HUMAN,
        remedy="close what is not needed on that Mac",
    )


def evaluate_sleep(reads: Reads, ctx: CheckContext) -> Finding:
    """Whether the Mac goes to sleep by itself and leaves the cluster."""
    minutes = reads.get("sleep_minutes")
    if not isinstance(minutes, int):
        return Finding("sleep", "unknown", "pmset did not say when this Mac sleeps")
    if minutes == 0:
        return Finding("sleep", "ok", "this Mac does not sleep by itself")
    return Finding(
        "sleep",
        "warn",
        f"this Mac sleeps after {minutes} idle minutes, and the node goes offline "
        "when it does",
        verdict=FIXABLE,
        remedy=SLEEP_REMEDY,
    )


#: The agent's own installer, run by the user it belongs to.
BOOT_REMEDY = (
    '"$HOME/Library/Application Support/spark-pulse/agent/current/bin/'
    'spark-pulse-agent" install --boot-only'
)


def evaluate_boot(reads: Reads, ctx: CheckContext) -> Finding:
    """Whether the agent comes back after a reboot nobody logs in after."""
    if reads.flag("boot_job"):
        return Finding("boot", "ok", "the agent starts at boot")
    if reads.flag("auto_login"):
        return Finding("boot", "ok", "the agent starts at boot, by automatic login")
    if reads.get("boot_job") is None:
        return Finding(
            "boot", "unknown", "this agent is too old to say what starts it at boot"
        )
    return Finding(
        "boot",
        "warn",
        "the agent starts only when somebody logs in, so after a reboot this Mac "
        "stays offline until then",
        verdict=FIXABLE,
        remedy=BOOT_REMEDY,
    )


MAC_CHECKS: tuple[Check, ...] = (
    Check(
        "memory-pressure",
        "host",
        "light",
        "mac",
        evaluate_memory_pressure,
        systems=("darwin",),
    ),
    Check("sleep", "host", "light", "mac", evaluate_sleep, systems=("darwin",)),
    Check("boot", "host", "light", "mac", evaluate_boot, systems=("darwin",)),
)
