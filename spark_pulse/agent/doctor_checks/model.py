"""The shapes the doctor's catalogue is made of. Pure: no I/O, no transport.

A :class:`Check` says *what to ask a node* (``read``, the name of one of the
agent's own typed reads, :mod:`spark_pulse.agent.diagnosis`) and *how to word the
answer* (``evaluate``). Nothing here is a command line: the agent holds the
catalogue of reads, takes them itself, and sends back typed readings.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

#: What the doctor calls a finding it can act on, and what it calls one it
#: cannot. The third value is a real category, not a euphemism for the second.
FIXABLE = "fixable-here"
NEEDS_DECISION = "needs-a-decision"
NEEDS_HUMAN = "needs-a-human-on-that-machine"
NOTHING_TO_DO = "nothing-to-do"

#: The systems of a check that reads the same on all of them.
EVERY_SYSTEM = ("linux", "darwin")

CATEGORIES = ("agent", "runtime", "gpu", "fabric", "host", "kernel", "identity")

#: ``light`` is cheap and safe to run every few minutes; ``full`` is on demand.
TIERS = ("light", "full")

#: ``none`` runs as the agent's own user. ``helper-read`` needs root and names a
#: read action of the privileged helper; with no dispatcher it is unknown.
PRIVILEGES = ("none", "helper-read")

#: Below this on the identity filesystem, an image pull will fail.
LOW_DISK_BYTES = 5 * 1024 * 1024 * 1024

#: Beyond this, a certificate a node was issued may be rejected by the node
#: itself. Certificates are backdated five minutes precisely so a small skew is
#: harmless; this is the point at which it stops being small.
CLOCK_SKEW_SECONDS = 120.0


@dataclass(frozen=True)
class Finding:
    """One thing the doctor looked at."""

    check: str
    status: str  # ok | warn | broken | unknown
    detail: str
    #: Which channel established this. ``agent``, ``ssh``, or ``control-plane``.
    channel: str = "control-plane"
    verdict: str = NOTHING_TO_DO
    remedy: str = ""
    #: Set only on a node clean-up (``tuning-*``): what it reads as on this
    #: node and the commands that apply and undo it. The page offers Apply and
    #: Restore from this, and the generic repair never acts on a finding that
    #: carries it — a clean-up is changed when it is named, never as a side
    #: effect of fixing something else.
    tuning: dict[str, Any] | None = None
    #: The catalogue's category and tier for a finding a catalogued check
    #: produced; empty for the ones still written by hand.
    category: str = ""
    tier: str = ""
    #: The numeric readings a delta check took, for the sweep (#271) to store
    #: and hand back as ``CheckContext.previous``. ``None`` for every check
    #: that is not a delta.
    readings: dict[str, float] | None = None
    #: Set only on a helper finding (#303): a treat that names ``helper`` can
    #: install it here. The generic repair never does; the operator asks for it.
    install: bool = False
    #: A stable, typed marker for what a check read, for a repair row to key on
    #: instead of a status or a sentence (``persistence_disabled``). Empty for
    #: every finding that has no repair keyed this way.
    reading: str = ""
    #: Set only on the sudoers finding: the drop-ins a repair would write. A
    #: drop-in this machine's sudo cannot take, or that could not be judged, is
    #: never in it; empty means there is nothing to write.
    dropins: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"


#: What the agent's own ``reason_code`` for a read it could not take says. The
#: agent produces no English; this is where it becomes the operator's.
REASON_WORDS = {
    "timeout": "the agent's read took too long and was stopped",
    "deadline": "the agent did not finish this read in time",
    "unmeasured": "the agent could not measure this",
    "unreadable": "the node refused the agent this read",
    "refused_path": "the agent reads only directories under its own home, or a "
    "directory it owns that is not a system path",
    "not_owned": "the directory is not one the agent owns, or does not exist",
    "no_home": "the agent has no home directory to look in",
    "invalid_unit": "the unit name was refused by the agent",
    "before_epoch": "the node's clock reads before 1970",
    "unknown_check": "this agent does not know the read; update the agent",
}


def reason_words(reason: str) -> str:
    return REASON_WORDS.get(reason, f"the agent could not read this: {reason}")


@dataclass(frozen=True)
class Row:
    """One row of a typed read: a device, a peer, a unit."""

    subject: str
    kind: str = ""
    values: Mapping[str, Any] = field(default_factory=dict)
    status: str = "ok"
    reason: str = ""


@dataclass(frozen=True)
class Reads:
    """What the agent read for one check, as typed values.

    ``reachable`` false means the agent never answered (no stream, a dropped
    call, an agent too old for the operation): that is *unknown*, kept apart
    from a read that ran and found something, which is a fact to judge.
    ``status``/``reason`` are the agent's own word for a read it could not take
    (``timeout``, ``unmeasured``): also unknown, never a pass.
    """

    reachable: bool = True
    error: str = ""
    status: str = "ok"
    reason: str = ""
    values: Mapping[str, Any] = field(default_factory=dict)
    rows: tuple[Row, ...] = ()

    def get(self, name: str, default: Any = None) -> Any:
        return self.values.get(name, default)

    def text(self, name: str) -> str:
        value = self.values.get(name, "")
        return value if isinstance(value, str) else str(value)

    def flag(self, name: str) -> bool:
        return bool(self.values.get(name, False))

    def listing(self, name: str) -> tuple[str, ...]:
        value = self.values.get(name, ())
        return tuple(value) if isinstance(value, (list, tuple)) else ()

    def rows_of(self, kind: str) -> tuple[Row, ...]:
        return tuple(r for r in self.rows if r.kind == kind)


@dataclass(frozen=True)
class FabricRecord:
    """What the registry records about a node's ConnectX fabric, and who is on
    the other end of it. Empty when no fabric apply has been verified."""

    ethernet_interface: str = ""
    infiniband_interfaces: tuple[str, ...] = ()
    #: Every address the node holds on the fabric (bare, no prefix).
    addresses: tuple[str, ...] = ()
    #: The peers' fabric addresses that share a /24 with one of ours.
    peer_addresses: tuple[str, ...] = ()

    @property
    def configured(self) -> bool:
        return bool(self.addresses)


@dataclass(frozen=True)
class CheckContext:
    """What a check may know besides its own command output."""

    #: The node's ``NodeFacts`` as the hub holds them, or ``None``.
    facts: Any = None
    #: Wall-clock seconds on the control plane when the check ran.
    now: float = 0.0
    #: The container runtime the run backend found (``docker``, ``podman``…).
    runtime: str = ""
    #: The machine the control plane itself runs on: its agent is a child of
    #: the ``spark-pulse`` service, not a unit of its own.
    control_node: bool = False
    #: This check's last stored numeric readings; ``None`` until the sweep
    #: stores them (#271), so a delta check is pure.
    previous: Mapping[str, float] | None = None
    #: How long ago those were taken, in seconds, when that is known.
    previous_age: float | None = None
    #: The registry's fabric record for this node, or ``None``.
    fabric: FabricRecord | None = None
    #: The capabilities a running, current helper actions unit serves
    #: (``action.configure_fabric_port``...); empty with no helper or one that
    #: is not current, so a check that subtracts them changes nothing then.
    helper_capabilities: frozenset[str] = frozenset()
    #: The ``gpu.xid`` events the control plane stored for this node in the last
    #: 24 h as ``(code, epoch seconds)``, or ``None`` when they could not be
    #: read (which is not the same as there being none).
    stored_xids: tuple[tuple[int, float], ...] | None = None
    #: The node's system, ``linux`` or ``darwin``: what it reports, or reported
    #: when it enrolled.
    system: str = "linux"


@dataclass(frozen=True)
class Check:
    id: str
    category: str
    tier: str
    #: The agent read that answers it (``Diagnose.checks``). Several checks may
    #: share one: the fabric's ports, MTU and registry all read ``fabric``.
    read: str
    #: ``None`` says the check is not meaningful on this node after all (the
    #: read found no RoCE hardware): nothing is reported, not even an ``ok``.
    evaluate: Callable[[Reads, CheckContext], Finding | None]
    privilege: str = "none"
    #: For ``helper-read``: the read action that serves it.
    helper_action: str = ""
    #: Whether the check is meaningful on this node (the docker socket says
    #: nothing about a Podman node). Default: always.
    applies: Callable[[CheckContext], bool] = field(default=lambda ctx: True)
    #: The systems the check means anything on. One that is not this node's is
    #: left out, never reported as unknown.
    systems: tuple[str, ...] = ("linux",)

    def runs_on(self, ctx: CheckContext) -> bool:
        """Whether this node has the check at all."""
        return ctx.system in self.systems and self.applies(ctx)


@dataclass(frozen=True)
class FleetFinding:
    """A fleet check's finding and the nodes it concerns."""

    node_ids: tuple[str, ...]
    finding: Finding


@dataclass(frozen=True)
class FleetCheck:
    """A check over every node at once (a skew between nodes is a fact about
    the pair). ``evaluate`` takes each node's light-tier readings, keyed by
    node id, then the agent read's name."""

    id: str
    category: str
    evaluate: Callable[[Mapping[str, Mapping[str, Reads]]], Sequence[FleetFinding]]
    tier: str = "light"
