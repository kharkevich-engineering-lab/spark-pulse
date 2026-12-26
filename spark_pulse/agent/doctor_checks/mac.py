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
)
