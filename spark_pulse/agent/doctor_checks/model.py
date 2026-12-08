"""The shapes the doctor's catalogue is made of. Pure: no I/O, no transport.

A :class:`Check` says *what to ask a node* (``commands``, read-only shell lines
the agent runs as ``RunHostProbe``) and *how to read the answer* (``evaluate``),
and nothing about how the question travels. The doctor, and later the
continuous sweep, run the same check over whichever channel they have.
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

CATEGORIES = ("agent", "runtime", "gpu", "fabric", "host", "kernel", "identity")

#: ``light`` is cheap and safe to run every few minutes; ``full`` is on demand.
TIERS = ("light", "full")

#: ``none`` runs as the agent's own user. ``helper-read`` needs root and names a
#: read action of the privileged helper; with no dispatcher it is unknown.
PRIVILEGES = ("none", "helper-read")

NEEDS = ("agent", "ssh")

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

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class Outcome:
    """One command's result in the shape the checks read.

    ``reachable`` false means the command never ran (no agent, a dropped
    stream, an agent too old for the op): that is *unknown*, kept apart from a
    command that ran and failed, which is a fact to read.
    """

    reachable: bool
    returncode: int = 1
    stdout: str = ""
    stderr: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.reachable and self.returncode == 0

    @property
    def message(self) -> str:
        text = (self.stderr or self.stdout or self.error or "").strip()
        return text.splitlines()[0][:200] if text else ""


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
    #: The registry's fabric record for this node, or ``None``.
    fabric: FabricRecord | None = None
    #: The capabilities a running, current helper actions unit serves
    #: (``action.configure_fabric_port``...); empty with no helper or one that
    #: is not current, so a check that subtracts them changes nothing then.
    helper_capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Check:
    id: str
    category: str
    tier: str
    commands: tuple[str, ...]
    #: ``None`` says the check is not meaningful on this node after all (the
    #: probe found no RoCE hardware): nothing is reported, not even an ``ok``.
    evaluate: Callable[[Sequence[Outcome], CheckContext], Finding | None]
    privilege: str = "none"
    needs: tuple[str, ...] = ("agent",)
    #: For ``helper-read``: the read action that serves it.
    helper_action: str = ""
    #: Whether the check is meaningful on this node (the docker socket says
    #: nothing about a Podman node). Default: always.
    applies: Callable[[CheckContext], bool] = field(default=lambda ctx: True)
    #: Commands that depend on the context (one ping per peer). ``commands``
    #: then holds the template, which is what the read-only ratchet reads.
    expand: Callable[[CheckContext], tuple[str, ...]] | None = None
    #: Only the node's agent can answer it. A check that is not agent-only has
    #: a reader over SSH for when the agent did not answer; one that is stays
    #: ``unknown`` rather than logging a node in to read a fabric counter.
    agent_only: bool = False

    def commands_for(self, ctx: CheckContext) -> tuple[str, ...]:
        return self.expand(ctx) if self.expand else self.commands


@dataclass(frozen=True)
class FleetFinding:
    """A fleet check's finding and the nodes it concerns."""

    node_ids: tuple[str, ...]
    finding: Finding


@dataclass(frozen=True)
class FleetCheck:
    """A check over every node at once (a skew between nodes is a fact about
    the pair). ``evaluate`` takes each node's light-tier readings, keyed by
    node id, then check id, then the outcomes of that check's commands."""

    id: str
    category: str
    evaluate: Callable[
        [Mapping[str, Mapping[str, Sequence[Outcome]]]], Sequence[FleetFinding]
    ]
    tier: str = "light"
