"""The doctor's catalogue of checks. Pure: no I/O, no transport.

:mod:`spark_pulse.agent.doctor` asks a node's agent for the typed reads the
checks name (``Diagnose``, :mod:`spark_pulse.agent.diagnosis`) and words each
answer with the check's own ``evaluate``; the same catalogue is what the
continuous sweep reuses. A check that needs a privileged read names the helper
action that serves it and is *unknown* until a dispatcher exists — never
``ok``. A check the agent could not answer is *unknown* too: nothing here logs
a node in to read it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Mapping, Sequence

from spark_pulse.agent.doctor_checks.mac import MAC_CHECKS
from spark_pulse.agent.doctor_checks.model import (
    CATEGORIES,
    CLOCK_SKEW_SECONDS,
    FIXABLE,
    LOW_DISK_BYTES,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    PRIVILEGES,
    REASON_WORDS,
    TIERS,
    Check,
    CheckContext,
    FabricRecord,
    Finding,
    FleetCheck,
    FleetFinding,
    Reads,
    Row,
    reason_words,
)
from spark_pulse.agent.doctor_checks.fabric import FABRIC_CHECKS, FLEET_CHECKS
from spark_pulse.agent.doctor_checks.gpu import GPU_CHECKS
from spark_pulse.agent.doctor_checks.helper import (
    CHECK_IDS as HELPER_CHECK_IDS,
    evaluate_helper,
    served_capabilities,
    cannot_install as helper_cannot_install,
    currency as helper_currency,
    unknown_findings as unknown_helper_findings,
)
from spark_pulse.agent.doctor_checks.host import HOST_CHECKS, TIME_SYNC_REMEDY
from spark_pulse.agent.doctor_checks.kernel import KERNEL_CHECKS
from spark_pulse.agent.doctor_checks.node import (
    BUILDKIT_INVALID_DATABASE_REMEDY,
    DAEMON_DOWN_REMEDY,
    NODE_CHECKS,
    evaluate_clock,
    evaluate_disk,
)

__all__ = [
    "BUILDKIT_INVALID_DATABASE_REMEDY",
    "DAEMON_DOWN_REMEDY",
    "CATEGORIES",
    "CHECKS",
    "FABRIC_CHECKS",
    "FLEET_CHECKS",
    "GPU_CHECKS",
    "HELPER_CHECK_IDS",
    "HOST_CHECKS",
    "KERNEL_CHECKS",
    "CLOCK_SKEW_SECONDS",
    "FIXABLE",
    "LOW_DISK_BYTES",
    "NEEDS_DECISION",
    "NEEDS_HUMAN",
    "NOTHING_TO_DO",
    "PRIVILEGES",
    "REASON_WORDS",
    "SSH_ONLY",
    "TIME_SYNC_REMEDY",
    "AGENT_SERVICE_CHECKS",
    "TIERS",
    "Check",
    "FabricRecord",
    "CheckContext",
    "Finding",
    "FleetCheck",
    "FleetFinding",
    "Reads",
    "Row",
    "check_for",
    "evaluate_clock",
    "evaluate_disk",
    "evaluate_fleet",
    "evaluate_helper",
    "served_capabilities",
    "helper_cannot_install",
    "helper_currency",
    "unknown_helper_findings",
    "evaluate_reads",
]

#: Every catalogued check, in the order the doctor reports them.
CHECKS: tuple[Check, ...] = (
    NODE_CHECKS + FABRIC_CHECKS + GPU_CHECKS + HOST_CHECKS + KERNEL_CHECKS + MAC_CHECKS
)

#: The checks about the agent's own service: the unit and lingering. They are
#: what the agent cannot say when it is down, so these two alone are read over
#: SSH when it did not answer. Every other check reads ``unknown`` then.
AGENT_SERVICE_CHECKS: frozenset[str] = frozenset({"unit", "linger"})

#: What only a login can answer: the identity files and the node's own view of
#: the control plane. Their commands are built from the install's paths and run
#: only over the bootstrap SSH session.
SSH_ONLY: tuple[str, ...] = ("identity", "reachability")


def check_for(check_id: str) -> Check | None:
    for check in CHECKS:
        if check.id == check_id:
            return check
    return None


def evaluate_reads(
    check: Check, reads: Reads, ctx: CheckContext, *, channel: str
) -> Finding | None:
    """One check's finding from the agent's typed reading, with the catalogue's
    category and tier stamped on and the channel it was read over.

    A read the agent never answered, or answered it could not take, makes the
    check ``unknown`` with the reason: unknown is not zero, and it is never read
    as ``ok``.
    """
    if check.privilege == "helper-read":
        finding = Finding(
            check.id,
            "unknown",
            f"needs the helper: {check.helper_action or 'a privileged read'} "
            "has no dispatcher yet",
        )
    elif not reads.reachable:
        finding = Finding(
            check.id, "unknown", reads.error or "the node could not be asked"
        )
    elif reads.status != "ok":
        finding = Finding(
            check.id,
            "unknown",
            reason_words(reads.reason),
        )
    else:
        found = check.evaluate(reads, ctx)
        if found is None:
            return None
        finding = found
    return replace(finding, channel=channel, category=check.category, tier=check.tier)


def evaluate_fleet(
    readings: Mapping[str, Mapping[str, Reads]],
    checks: Sequence[FleetCheck],
) -> list[FleetFinding]:
    """Every fleet check over each node's light-tier readings, keyed by node id
    and then by the agent read's name."""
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
