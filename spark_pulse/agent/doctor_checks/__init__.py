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
    FabricRecord,
    Finding,
    FleetCheck,
    FleetFinding,
    Outcome,
)
from spark_pulse.agent.doctor_checks.fabric import FABRIC_CHECKS, FLEET_CHECKS
from spark_pulse.agent.doctor_checks.helper import (
    CHECK_IDS as HELPER_CHECK_IDS,
    evaluate_helper,
    served_capabilities,
    cannot_install as helper_cannot_install,
    currency as helper_currency,
    unknown_findings as unknown_helper_findings,
)
from spark_pulse.agent.doctor_checks.node import (
    BUILDKIT_INVALID_DATABASE_REMEDY,
    NODE_CHECKS,
    evaluate_clock,
    evaluate_disk,
    free_bytes,
)

__all__ = [
    "BUILDKIT_INVALID_DATABASE_REMEDY",
    "CATEGORIES",
    "CHECKS",
    "FABRIC_CHECKS",
    "FLEET_CHECKS",
    "HELPER_CHECK_IDS",
    "CLOCK_SKEW_SECONDS",
    "FIXABLE",
    "LOW_DISK_BYTES",
    "NEEDS",
    "NEEDS_DECISION",
    "NEEDS_HUMAN",
    "NOTHING_TO_DO",
    "PRIVILEGES",
    "SSH_ONLY",
    "SSH_READABLE",
    "TIERS",
    "Check",
    "FabricRecord",
    "CheckContext",
    "Finding",
    "FleetCheck",
    "FleetFinding",
    "Outcome",
    "check_for",
    "evaluate_clock",
    "evaluate_disk",
    "evaluate_fleet",
    "evaluate_helper",
    "served_capabilities",
    "helper_cannot_install",
    "helper_currency",
    "unknown_helper_findings",
    "evaluate_outputs",
    "free_bytes",
]

#: Every catalogued check, in the order the doctor reports them.
CHECKS: tuple[Check, ...] = NODE_CHECKS + FABRIC_CHECKS

#: The checks a login can read when the agent did not answer: every catalogued
#: check that is not agent-only. ``doctor._check_host`` holds the readers, and
#: ``tests/test_doctor_fabric.py`` holds the two lists equal.
SSH_READABLE: frozenset[str] = frozenset(c.id for c in CHECKS if not c.agent_only)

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
) -> Finding | None:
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
            found = check.evaluate(outputs, ctx)
            if found is None:
                return None
            finding = found
    return replace(finding, channel=channel, category=check.category, tier=check.tier)


def evaluate_fleet(
    readings: Mapping[str, Mapping[str, Sequence[Outcome]]],
    checks: Sequence[FleetCheck],
) -> list[FleetFinding]:
    """Every fleet check over each node's light-tier readings."""
    found: list[FleetFinding] = []
    for check in checks:
        for item in check.evaluate(readings):
            found.append(
                FleetFinding(
                    item.node_ids,
                    replace(item.finding, category=check.category, tier=check.tier),
                )
            )
    return found
