"""The doctor's node-local reads as typed values (#366).

``Diagnose`` is the operation the doctor asks a node's agent for what it used to
send as shell text. The agent holds the catalogue of reads (its unit, lingering,
the Docker socket, free disk, the clock, whether it can use its sudoers
drop-ins, the fabric, the engine caches' ownership, the node clean-ups), takes
each from ``/proc``, ``/sys``, ``statvfs`` or one direct ``exec`` with an argv,
and answers a typed finding per read. This module is the control plane's side of
that message: the request it builds and the :class:`~spark_pulse.agent.
doctor_checks.model.Reads` it hands the checks.

Nothing here is a command line. The request names *which* reads and carries the
values they need (peer addresses, directories, the units of the clean-ups an
operator selected); the wording stays in the checks.
"""

from __future__ import annotations

import re

from dataclasses import dataclass, field
from typing import Iterable

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import checks as node_checks
from spark_pulse.agent import node_tuning
from spark_pulse.agent.doctor_checks.model import Reads, Row

#: The reads the agent knows, in the order the doctor asks for them.
READS = (
    "unit",
    "linger",
    "docker_socket",
    "agent_identity",
    "agent_disk",
    "clock",
    "agent_privilege",
    "fabric",
    "fabric_counters",
    "versions",
    "fabric_peers",
    "engine_caches",
    "tunings",
)

#: What an agent that predates the operation answers.
OUTDATED = "carries no op"

#: What the doctor tells an operator whose agent predates the operation.
OUTDATED_ADVICE = "update the agent"

#: How long the agent gives a whole ``Diagnose`` request before it answers
#: *unknown* for whatever is left (``DEADLINE`` in ``diagnose.rs``; a test holds
#: the two equal).
DEADLINE_SECONDS = 60

#: What the hub waits beyond that: the agent answers for itself rather than the
#: hub giving up first and losing the whole report.
HUB_MARGIN_SECONDS = 15

HUB_TIMEOUT = DEADLINE_SECONDS + HUB_MARGIN_SECONDS

#: A unit name the doctor may hand a node: the characters of one, one of the
#: four suffixes it reads, and no leading ``-``. The agent checks the same rule.
UNIT_NAME = re.compile(r"^(?!-)[A-Za-z0-9@._:-]+\.(service|socket|timer|target|path)$")


def confined(path: str) -> bool:
    """A directory the agent will read: ``~/…`` with no ``..`` and no empty
    component, the same rule as ``confined`` in ``diagnose.rs``."""
    rest = path[2:] if path.startswith("~/") else ""
    return bool(rest) and all(part not in ("", "..") for part in rest.split("/"))


#: Where the agent keeps its identity when it runs as a system unit: the one
#: absolute directory ``identity_dirs`` may name (``SYSTEM_IDENTITY`` in
#: ``diagnose.rs``).
SYSTEM_IDENTITY = "/var/lib/spark-pulse/agent"


def clean_absolute(path: str) -> bool:
    """An absolute path at least two deep with no ``.``, ``..`` or empty part."""
    if not path.startswith("/"):
        return False
    parts = path[1:].split("/")
    return len(parts) >= 2 and all(p not in ("", ".", "..") for p in parts)


def identity_dir(path: str) -> bool:
    return confined(path) or path == SYSTEM_IDENTITY


def engine_dir(path: str) -> bool:
    """A cache the engine binds: under the home, or an absolute path such as an
    ``HF_HOME`` on another disk. The agent narrows the absolute ones further, to
    the one its own environment names."""
    return confined(path) or clean_absolute(path)


def valid_unit(name: str) -> bool:
    return bool(UNIT_NAME.fullmatch(name)) and not name.startswith("-")


@dataclass
class DiagnoseRequest:
    """Which reads, and what they need."""

    tier: str = "full"
    checks: list[str] = field(default_factory=list)
    unit: str = ""
    identity_dirs: list[str] = field(default_factory=list)
    peers: list[str] = field(default_factory=list)
    cache_dirs: list[str] = field(default_factory=list)
    #: ``(id, units, also)`` per node clean-up.
    tunings: list[tuple[str, list[str], list[str]]] = field(default_factory=list)
    counters: list[str] = field(default_factory=list)
    #: When the control plane sent it and when the answer arrived, on its own
    #: clock: the clock read is placed between the two. Never sent.
    sent_at: float = 0.0
    received_at: float = 0.0

    def to_pb(self) -> pb.Diagnose:
        for name in (self.unit, *(u for _, units, _ in self.tunings for u in units)):
            if name and not valid_unit(name):
                raise ValueError(f"not a unit name: {name!r}")
        for path in self.identity_dirs:
            if not identity_dir(path):
                raise ValueError(f"not an identity directory: {path!r}")
        for path in self.cache_dirs:
            if not engine_dir(path):
                raise ValueError(f"not an engine cache directory: {path!r}")
        return pb.Diagnose(
            tier=self.tier,
            checks=self.checks,
            unit=self.unit,
            identity_dirs=self.identity_dirs,
            peers=self.peers,
            cache_dirs=self.cache_dirs,
            tunings=[
                pb.TuningRead(id=i, units=units, also=also)
                for i, units, also in self.tunings
            ],
            counters=self.counters,
        )

    @classmethod
    def from_pb(cls, message: pb.Diagnose) -> "DiagnoseRequest":
        return cls(
            tier=message.tier,
            checks=list(message.checks),
            unit=message.unit,
            identity_dirs=list(message.identity_dirs),
            peers=list(message.peers),
            cache_dirs=list(message.cache_dirs),
            tunings=[(t.id, list(t.units), list(t.also)) for t in message.tunings],
            counters=list(message.counters),
        )


def tuning_request(tuning_ids: Iterable[str]) -> list[tuple[str, list[str], list[str]]]:
    """What the agent reads for each node clean-up the operator selected: the
    units it covers, and the one other reading it needs (the default target, the
    kernel's knob, the command line, the snaps)."""
    asked: list[tuple[str, list[str], list[str]]] = []
    for tuning_id in tuning_ids:
        tuning = node_tuning.tuning_for(tuning_id)
        if tuning is None:
            continue
        if tuning.id == "watermark_boost":
            asked.append((tuning.id, [], ["watermark"]))
        elif tuning.advisory:
            asked.append((tuning.id, [], ["cmdline"]))
        else:
            also = {"desktop": ["default_target"], "snapd": ["snaps"]}.get(
                tuning.id, []
            )
            asked.append((tuning.id, [*tuning.units, *tuning.stop_units], also))
    return asked


def _row(finding: node_checks.Finding) -> Row:
    return Row(
        subject=finding.subject,
        kind=finding.kind,
        values=dict(finding.readings),
        status=finding.status,
        reason=finding.reason,
    )


def reads_from(findings: Iterable[node_checks.Finding], check: str) -> Reads:
    """One read's answer: the scalar finding (no subject) and its rows."""
    mine = [f for f in findings if f.check == check]
    if not mine:
        return Reads(reachable=False, error="the agent did not answer this read")
    scalar = next((f for f in mine if not f.subject), None)
    rows = tuple(_row(f) for f in mine if f.subject)
    if scalar is None:
        return Reads(rows=rows)
    return Reads(
        status=scalar.status,
        reason=scalar.reason,
        values=dict(scalar.readings),
        rows=rows,
    )


def reads_of(message: pb.Diagnosis, asked: Iterable[str]) -> dict[str, Reads]:
    """Every asked read's answer. A read the agent did not answer is
    unreachable, never a pass."""
    findings = [node_checks.Finding.from_pb(f) for f in message.findings]
    return {check: reads_from(findings, check) for check in asked}


def unreachable(asked: Iterable[str], error: str) -> dict[str, Reads]:
    """The whole node could not be asked."""
    return {check: Reads(reachable=False, error=error) for check in asked}


def words_of(exc: Exception) -> tuple[str, bool]:
    """``(reason, outdated)`` for a transport failure."""
    reason = getattr(exc, "error_message", "") or str(exc)[:160] or type(exc).__name__
    return reason, OUTDATED in reason
