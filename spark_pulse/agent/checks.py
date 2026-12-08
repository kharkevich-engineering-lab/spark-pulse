"""The node-local checks as typed values (#364, #365).

``CheckNode`` is the one operation the pre-flight and the runtime checks ask a
node's agent. The agent reads the machine itself and judges what is purely about
the node, so what comes back is not text to parse but a finding per check: a
status, a ``reason_code`` and the readings the verdict rests on. These
dataclasses are the control plane's side of that message, and :class:`Checker`
is the seam the pre-flight asks through, so simulation and the tests swap the
transport at one place.

The wording is not here and not on the node: the control plane turns a
``reason_code`` into the operator's language (``tools/preflight.py`` for the
pre-flight, ``tools/backends/runtime_report.py`` for the runtime).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from spark_pulse.agent import agent_pb2 as pb

#: What a finding's status can be. ``unknown`` is "could not ask".
STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_BROKEN = "broken"
STATUS_UNKNOWN = "unknown"

#: The checks a request can name.
RUNTIME = "runtime"
GPU = "gpu"
MEMORY = "memory"
MEMORY_SHAPE = "memory_shape"
PORTS = "ports"
INTERFACES = "interfaces"
DISK = "disk"
FABRIC = "fabric"

#: The agent's own budgets for the runtime check, in seconds. They mirror
#: ``DAEMON_TIMEOUT`` and ``SYSTEMCTL_TIMEOUT`` in
#: ``agent/src/executor/checks/runtime.rs``; ``tests/test_runtime_checks.py``
#: reads that file and fails if the two drift.
AGENT_DAEMON_TIMEOUT = 20
AGENT_SYSTEMCTL_TIMEOUT = 10

#: How long the hub waits for ``CheckNode`` when the runtime check is asked:
#: the agent's worst case (the daemon, then ``systemctl``) and a margin, so a
#: slow agent answers *unknown* itself rather than the hub giving up first.
RUNTIME_CHECK_HUB_TIMEOUT = AGENT_DAEMON_TIMEOUT + AGENT_SYSTEMCTL_TIMEOUT + 5

#: ``WantedPath.role`` for "wherever the runtime keeps images".
IMAGE_STORE = "image_store"


class NodeChecksUnavailable(Exception):
    """The node could not be asked.

    ``outdated`` is the one reason worth its own word: an agent that predates
    the operation answers "command carries no op", and what the operator does
    about that is update it.
    """

    def __init__(self, reason: str, outdated: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.outdated = outdated


@dataclass
class CheckRequest:
    """What this deploy needs on this node, and the policy the verdicts use."""

    checks: list[str] = field(default_factory=list)
    #: ``(port, role, fatal)``: ``api`` · ``rendezvous`` · ``rpc``.
    ports: list[tuple[int, str, bool]] = field(default_factory=list)
    netdevs: list[str] = field(default_factory=list)
    ibdevs: list[str] = field(default_factory=list)
    #: ``(path, role, need_bytes)``. The caller sends the path it measures: for
    #: ``image_store`` the root the runtime check reported, which may be empty
    #: (then the agent says ``disk.unmeasured``); ``weights`` is a label.
    paths: list[tuple[str, str, int]] = field(default_factory=list)
    disk_headroom: float = 0.0
    shape_fragmented_below_percent: float = 0.0
    shape_min_free_bytes: int = 0
    shape_huge_block_bytes: int = 0

    def wants(self, check: str) -> bool:
        return check in self.checks

    def to_pb(self) -> pb.CheckNode:
        return pb.CheckNode(
            checks=self.checks,
            ports=[
                pb.WantedPort(port=int(p), role=role, fatal=bool(fatal))
                for p, role, fatal in self.ports
            ],
            netdevs=self.netdevs,
            ibdevs=self.ibdevs,
            paths=[
                pb.WantedPath(path=path, role=role, need_bytes=int(need))
                for path, role, need in self.paths
            ],
            disk_headroom=self.disk_headroom,
            shape_fragmented_below_percent=self.shape_fragmented_below_percent,
            shape_min_free_bytes=int(self.shape_min_free_bytes),
            shape_huge_block_bytes=int(self.shape_huge_block_bytes),
        )

    @classmethod
    def from_pb(cls, message: pb.CheckNode) -> "CheckRequest":
        return cls(
            checks=list(message.checks),
            ports=[(p.port, p.role, p.fatal) for p in message.ports],
            netdevs=list(message.netdevs),
            ibdevs=list(message.ibdevs),
            paths=[(p.path, p.role, p.need_bytes) for p in message.paths],
            disk_headroom=message.disk_headroom,
            shape_fragmented_below_percent=message.shape_fragmented_below_percent,
            shape_min_free_bytes=message.shape_min_free_bytes,
            shape_huge_block_bytes=message.shape_huge_block_bytes,
        )


@dataclass(frozen=True)
class Finding:
    """One check's answer: judged on the node, worded here."""

    check: str
    kind: str
    status: str
    reason: str
    subject: str = ""
    readings: dict[str, Any] = field(default_factory=dict)

    def get(self, name: str, default: Any = None) -> Any:
        return self.readings.get(name, default)

    @classmethod
    def from_pb(cls, message: pb.CheckFinding) -> "Finding":
        return cls(
            check=message.check,
            kind=message.kind,
            status=message.status,
            reason=message.reason_code,
            subject=message.subject,
            readings={r.name: _value(r) for r in message.readings},
        )

    def to_pb(self) -> pb.CheckFinding:
        return pb.CheckFinding(
            check=self.check,
            kind=self.kind,
            status=self.status,
            reason_code=self.reason,
            subject=self.subject,
            readings=[_reading(name, value) for name, value in self.readings.items()],
        )


def _value(reading: pb.Reading) -> Any:
    kind = reading.WhichOneof("value")
    if kind == "list":
        return list(reading.list.values)
    return getattr(reading, kind) if kind else None


def _reading(name: str, value: Any) -> pb.Reading:
    if isinstance(value, bool):
        return pb.Reading(name=name, flag=value)
    if isinstance(value, int):
        return pb.Reading(name=name, integer=value)
    if isinstance(value, float):
        return pb.Reading(name=name, number=value)
    if isinstance(value, (list, tuple, set)):
        return pb.Reading(name=name, list=pb.StringList(values=[str(v) for v in value]))
    return pb.Reading(name=name, text=str(value))


@dataclass(frozen=True)
class Gpu:
    index: int
    name: str
    #: ``None`` is ``[N/A]``: not reported, never zero.
    memory_total_mib: int | None = None
    memory_free_mib: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "memory_total_mib": self.memory_total_mib,
            "memory_free_mib": self.memory_free_mib,
        }


@dataclass
class NodeChecks:
    """The reply: the findings, and the readings the control plane still uses."""

    findings: list[Finding] = field(default_factory=list)
    runtime: str = ""
    storage_root: str = ""
    gpus: list[Gpu] = field(default_factory=list)
    mem_total_bytes: int | None = None
    mem_available_bytes: int | None = None
    listening_read: bool = False
    listening: list[int] = field(default_factory=list)
    #: The ``fabric`` check: ``RoceLink`` and ``NetworkInterface`` messages,
    #: the shape ``NodeFacts`` carries them in.
    roce_links: list[Any] = field(default_factory=list)
    interfaces: list[Any] = field(default_factory=list)

    def of_check(self, check: str) -> list[Finding]:
        return [f for f in self.findings if f.check == check]

    @classmethod
    def from_pb(cls, message: pb.NodeChecks) -> "NodeChecks":
        return cls(
            findings=[Finding.from_pb(f) for f in message.findings],
            runtime=message.runtime,
            storage_root=message.storage_root,
            gpus=[
                Gpu(
                    index=g.index,
                    name=g.name,
                    memory_total_mib=(
                        g.memory_total_mib if g.HasField("memory_total_mib") else None
                    ),
                    memory_free_mib=(
                        g.memory_free_mib if g.HasField("memory_free_mib") else None
                    ),
                )
                for g in message.gpus
            ],
            mem_total_bytes=(
                message.mem_total_bytes if message.HasField("mem_total_bytes") else None
            ),
            mem_available_bytes=(
                message.mem_available_bytes
                if message.HasField("mem_available_bytes")
                else None
            ),
            listening_read=message.listening_read,
            listening=list(message.listening),
            roce_links=list(message.roce_links),
            interfaces=list(message.interfaces),
        )

    def to_pb(self) -> pb.NodeChecks:
        reply = pb.NodeChecks(
            findings=[f.to_pb() for f in self.findings],
            runtime=self.runtime,
            storage_root=self.storage_root,
            listening_read=self.listening_read,
            listening=self.listening,
        )
        for gpu in self.gpus:
            entry = reply.gpus.add(index=gpu.index, name=gpu.name)
            if gpu.memory_total_mib is not None:
                entry.memory_total_mib = gpu.memory_total_mib
            if gpu.memory_free_mib is not None:
                entry.memory_free_mib = gpu.memory_free_mib
        reply.roce_links.extend(self.roce_links)
        reply.interfaces.extend(self.interfaces)
        if self.mem_total_bytes is not None:
            reply.mem_total_bytes = self.mem_total_bytes
        if self.mem_available_bytes is not None:
            reply.mem_available_bytes = self.mem_available_bytes
        return reply


class Checker(Protocol):
    """Asks one node's agent for its checks."""

    def check(self, request: CheckRequest) -> NodeChecks:
        """The node's answer, or :class:`NodeChecksUnavailable`."""
        ...

    def fabric(self, node_count: int = 1) -> Any | None:
        """The node's ConnectX fabric as its agent reports it, or ``None``.

        The agent reports its RoCE links and addresses on every heartbeat
        (``NodeFacts.roce_links``), which is what ``/api/fabric`` plans from;
        a node whose heartbeat carries none is asked for the same typed read
        with the ``fabric`` check.
        """
        ...
