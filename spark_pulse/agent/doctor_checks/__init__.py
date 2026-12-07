"""The doctor's catalogue of checks. Pure: no I/O, no transport.

:mod:`spark_pulse.agent.doctor` runs these over a node's agent
(``RunHostProbe``) and reads each answer with the check's own ``evaluate``;
the same catalogue is what the continuous sweep reuses. A check that needs a
privileged read names the helper action that serves it and is *unknown* until a
dispatcher exists — never ``ok``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Sequence

from spark_pulse.agent.doctor_checks.model import (
    CATEGORIES,
    CLOCK_SKEW_SECONDS,
    FIXABLE,
    LOW_DISK_BYTES,
    NEEDS,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    PRIVILEGES,
    TIERS,
    Check,
    CheckContext,
    Finding,
    FleetCheck,
    FleetFinding,
    Outcome,
)
from spark_pulse.agent.doctor_checks.node import (
    BUILDKIT_INVALID_DATABASE_REMEDY,
    NODE_CHECKS,
    free_bytes,
)

__all__ = [
    "BUILDKIT_INVALID_DATABASE_REMEDY",
    "CATEGORIES",
    "CHECKS",
    "CLOCK_SKEW_SECONDS",
    "FIXABLE",
    "FLEET_CHECKS",
    "LOW_DISK_BYTES",
    "NEEDS",
    "NEEDS_DECISION",
    "NEEDS_HUMAN",
    "NOTHING_TO_DO",
    "PRIVILEGES",
    "SSH_ONLY",
    "TIERS",
    "Check",
    "CheckContext",
    "Finding",
    "FleetCheck",
    "FleetFinding",
    "Outcome",
    "check_for",
    "evaluate_fleet",
    "evaluate_outputs",
    "free_bytes",
]

#: Every catalogued check, in the order the doctor reports them.
CHECKS: tuple[Check, ...] = NODE_CHECKS

#: Checks over every node at once (#269's ``fleet-skew`` is the first).
FLEET_CHECKS: tuple[FleetCheck, ...] = ()

#: What only a login can answer: the identity files and the node's own view of
#: the control plane. Their commands are built from the install's paths, so
#: they are not catalogued as fixed lines.
SSH_ONLY: tuple[str, ...] = ("identity", "reachability")


def check_for(check_id: str) -> Check | None:
    for check in CHECKS:
        if check.id == check_id:
            return check
    return None


def evaluate_outputs(
    check: Check, outputs: Sequence[Outcome], ctx: CheckContext, *, channel: str
) -> Finding:
    """One check's finding from its commands' outcomes, with the catalogue's
    category and tier stamped on and the channel it was read over.

    A command that never ran makes the check ``unknown`` with the transport's
    reason: unknown is not zero, and it is never read as ``ok``.
    """
    if check.privilege == "helper-read":
        finding = Finding(
            check.id,
            "unknown",
            f"needs the helper: {check.helper_action or 'a privileged read'} "
            "has no dispatcher yet",
        )
    else:
        down = next((o for o in outputs if not o.reachable), None)
        if down is not None:
            finding = Finding(
                check.id, "unknown", down.error or "the node could not be asked"
            )
        else:
            finding = check.evaluate(outputs, ctx)
    return replace(finding, channel=channel, category=check.category, tier=check.tier)


def evaluate_fleet(
    readings: Mapping[str, Mapping[str, Sequence[Outcome]]],
    checks: Sequence[FleetCheck] | None = None,
) -> list[FleetFinding]:
    """Every fleet check over each node's light-tier readings."""
    found: list[FleetFinding] = []
    for check in FLEET_CHECKS if checks is None else checks:
        for item in check.evaluate(readings):
            found.append(
                FleetFinding(
                    item.node_ids,
                    replace(item.finding, category=check.category, tier=check.tier),
                )
            )
    return found
