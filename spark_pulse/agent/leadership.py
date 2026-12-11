"""What a control-plane replica tells an agent when it is not the leader.

#281 gives the agent a list of control endpoints and the wire to follow a
hint; #284 supplies the lease that decides who the leader is. Until then
nothing here is ever *non-empty*: a single control plane is always the leader,
so ``leader_check`` is ``None`` and no ``NotLeader`` frame or status is sent.

The shape is one callable, kept apart from the servicers so the lease can plug
in without either of them changing: it answers ``None`` while this process is
the leader and a :class:`NotLeaderInfo` otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Sequence

__all__ = [
    "LeadershipError",
    "NotLeader",
    "WriteContended",
    "NotLeaderInfo",
    "LeaderCheck",
    "EndpointsSource",
    "NOT_LEADER_DETAIL",
    "LEADER_METADATA",
    "ENDPOINTS_METADATA",
    "TERM_METADATA",
    "REFUNDED_METADATA",
    "trailing_metadata",
]


class LeadershipError(RuntimeError):
    """Base of what the lease refuses a write with: ``NotLeader`` (this process
    is not the leader) and ``WriteContended`` (the lease row was busy). A
    background writer re-raises it out of a broad ``except`` rather than
    carrying on as though its write had landed."""


class NotLeader(LeadershipError):
    """This process does not hold the lease, so it may not write a run record."""


class WriteContended(LeadershipError):
    """A fenced write could not get the lease row's share lock in time. Only
    that write fails (and may be retried); it says nothing about leadership."""


@dataclass(frozen=True)
class NotLeaderInfo:
    """Where the leader is, as far as this replica knows."""

    #: The leader's agent address (``host:port``), or "" when unknown.
    leader: str = ""
    #: Every replica's agent address this one knows of.
    endpoints: tuple[str, ...] = ()
    #: The term this replica last saw; 0 when it holds none.
    term: int = 0


#: ``None`` while this process is the leader; otherwise who is.
LeaderCheck = Callable[[], "NotLeaderInfo | None"]

#: The replicas' agent addresses, for ``Welcome.endpoints``.
EndpointsSource = Callable[[], Sequence[str]]

#: The status detail of a refused ``Enroll``/``Renew`` on a standby. Those two
#: are unary calls with no ``NotLeader`` message to carry, so the refusal is a
#: ``FAILED_PRECONDITION`` with this detail and the hint in trailing metadata.
NOT_LEADER_DETAIL = "not the leader"

LEADER_METADATA = "x-spark-pulse-leader"
ENDPOINTS_METADATA = "x-spark-pulse-endpoints"
TERM_METADATA = "x-spark-pulse-term"

#: Trailing metadata on an `UNAVAILABLE` that says the control plane failed
#: *after* redeeming the token and gave it back. Only a marked one is retried
#: on the same target and then the next; an unmarked `UNAVAILABLE` after the
#: request went out may have been acted on.
REFUNDED_METADATA = "x-spark-pulse-refunded"

#: Trailing metadata on a `PERMISSION_DENIED` Hello that carries the ledger's
#: own verdict (`not-enrolled` · `awaiting` · `denied`). A refusal without it is
#: not a standing: the node reads it as unreachable, never as denied.
STANDING_METADATA = "x-spark-pulse-standing"


def trailing_metadata(info: NotLeaderInfo) -> tuple[tuple[str, str], ...]:
    """The hint as gRPC trailing metadata (comma-separated endpoints)."""
    return (
        (LEADER_METADATA, info.leader),
        (ENDPOINTS_METADATA, ",".join(info.endpoints)),
        (TERM_METADATA, str(info.term)),
    )
