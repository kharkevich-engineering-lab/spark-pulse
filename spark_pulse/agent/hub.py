"""Which nodes are connected, and how the control plane talks to them.

The hub is the control plane's half of the transport. It owns one
:class:`AgentConnection` per connected agent, correlates commands with the
results that come back, and — the part that matters — is the single place
where "no result" is turned into :class:`~spark_pulse.agent.errors.NodeUnreachable`.

Three properties are enforced here rather than hoped for:

**A command with no answer is unreachable, never failed.** Every path that can
end without a result — the node was never connected, the stream dropped, the
deadline passed, the control plane is shutting down — resolves the pending
future with ``NodeUnreachable``. There is no code path in this file that
manufactures a failure for a node that did not answer, and that is checked by
a test.

**Liveness is the command channel.** The agent dials in and holds one stream,
so heartbeat liveness and command-channel liveness are the same fact. There is
no separate probe that can disagree with the thing it is probing.

**Three states, not two** (§3.3). ``healthy`` when a heartbeat arrived within
:data:`SUSPECT_AFTER`; ``unknown`` between there and :data:`DEAD_AFTER`;
``dead`` beyond it. The middle state is the one every system in the survey
grew afterwards and the one most expensive to retrofit, so it is here from the
start. Note what the hub does *not* do with it: nothing. It reports. Acting on
silence — and specifically never tearing down a gang because the control plane
lost contact with a node while rank 0 is still serving — is the caller's
decision, on the caller's timings.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import control_state
from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason
from spark_pulse.agent.leadership import NotLeader

logger = logging.getLogger(__name__)

__all__ = [
    "SUSPECT_AFTER",
    "DEAD_AFTER",
    "DEFAULT_COMMAND_TIMEOUT",
    "Liveness",
    "AgentHub",
    "AgentConnection",
    "ConnectedNode",
]

#: A node that has not been heard from for this long is *suspect*. Silent:
#: nothing is torn down, nothing is reported as broken (§3.3's table).
SUSPECT_AFTER = 15.0

#: And beyond this, *unreachable*. Still no action on the workload — evidence
#: of death acts in seconds, inference from silence waits minutes.
DEAD_AFTER = 60.0

#: How long a command waits for its result before the outcome is declared
#: unknown. Deliberately generous: a pull of a 40 GB image is a command, and a
#: deadline shorter than the work turns a slow success into a false unknown.
#: Callers with a tighter budget pass their own.
DEFAULT_COMMAND_TIMEOUT = 900.0


class Liveness(str, Enum):
    """Three states, because two is never enough."""

    HEALTHY = "healthy"
    UNKNOWN = "unknown"
    DEAD = "dead"


@dataclass(frozen=True, slots=True)
class ConnectedNode:
    """A snapshot of one connected agent, for the API and for operators."""

    node_id: str
    connected_at: float
    last_seen: float
    liveness: Liveness
    agent_version: str
    facts: pb.NodeFacts


class AgentConnection:
    """One agent's stream, from the control plane's side.

    Owns an outbound queue (the servicer's writer drains it) and the pending
    results keyed by command id. Every future it holds is resolved exactly
    once, either with a result that arrived or with ``NodeUnreachable``.
    """

    def __init__(self, node_id: str, *, agent_version: str = "", facts=None):
        self.node_id = node_id
        self.agent_version = agent_version
        self.facts = facts or pb.NodeFacts()
        #: Whether the agent has sent its facts on this connection. Until it
        #: has, ``facts`` is empty because nothing is known, which is not an
        #: agent that lists no capabilities.
        self.facts_received = facts is not None
        self.connected_at = time.monotonic()
        self.last_seen = self.connected_at
        #: When ``facts`` last arrived, on this process's monotonic clock.
        self.facts_at = self.connected_at
        self.outbox: asyncio.Queue[pb.ControlMessage] = asyncio.Queue()
        self.closed = asyncio.Event()
        self._pending: dict[str, asyncio.Future[pb.CommandResult]] = {}
        self._progress: dict[str, Callable[[dict[str, Any]], None]] = {}

    # ── Bookkeeping ──────────────────────────────────────────────────────

    def touch(self, facts: pb.NodeFacts | None = None) -> None:
        self.last_seen = time.monotonic()
        if facts is not None and facts.ByteSize():
            self.facts = facts
            self.facts_received = True
            self.facts_at = self.last_seen

    def liveness(self, *, now: float | None = None) -> Liveness:
        age = (now if now is not None else time.monotonic()) - self.last_seen
        if age < SUSPECT_AFTER:
            return Liveness.HEALTHY
        if age < DEAD_AFTER:
            return Liveness.UNKNOWN
        return Liveness.DEAD

    def snapshot(self) -> ConnectedNode:
        return ConnectedNode(
            node_id=self.node_id,
            connected_at=self.connected_at,
            last_seen=self.last_seen,
            liveness=self.liveness(),
            agent_version=self.agent_version,
            facts=self.facts,
        )

    # ── Commands ─────────────────────────────────────────────────────────

    def send(
        self,
        command: pb.Command,
        *,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> asyncio.Future[pb.CommandResult]:
        """Queue a command and return the future its result will land in."""
        future: asyncio.Future[pb.CommandResult] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[command.command_id] = future
        if progress is not None:
            self._progress[command.command_id] = progress
        self.outbox.put_nowait(pb.ControlMessage(command=command))
        return future

    def cancel_command(self, command_id: str, epoch: int) -> None:
        """Ask the agent to stop a command that is still running. The epoch is
        the control plane's, so a node fences a cancel as it fences a command."""
        self.outbox.put_nowait(
            pb.ControlMessage(cancel=pb.Cancel(command_id=command_id, epoch=epoch))
        )

    def deliver(self, result: pb.CommandResult) -> None:
        """Hand a result to whoever is waiting for it."""
        self._progress.pop(result.command_id, None)
        future = self._pending.pop(result.command_id, None)
        if future is None or future.done():
            # A result for a command nobody is waiting for: the caller gave up
            # first. Dropped rather than logged as an error — it is the normal
            # consequence of a deadline, not a fault.
            return
        future.set_result(result)

    def deliver_progress(self, message: pb.Progress) -> None:
        callback = self._progress.get(message.command_id)
        if callback is None:
            return
        from spark_pulse.agent import codec

        try:
            if message.HasField("snapshot"):
                callback(codec.decode_snapshot_progress(message.snapshot))
            else:
                callback(codec.decode_pull_progress(message.pull))
        except Exception as exc:  # pragma: no cover — a caller's callback
            logger.warning("progress callback for %s raised: %s", self.node_id, exc)

    def abandon(self, reason: UnreachableReason, detail: str = "") -> None:
        """Fail every command still in flight as *unknown*.

        Called when the stream ends, for any reason at all. This is the one
        moment where an in-flight operation's outcome becomes unknowable, and
        the only honest thing to say about it is that it is unknown — so that
        is the only thing said. A caller that receives this must not release
        the node's GPU or ports: the container may still be running.
        """
        self.closed.set()
        pending, self._pending = self._pending, {}
        self._progress.clear()
        for future in pending.values():
            if not future.done():
                future.set_exception(NodeUnreachable(self.node_id, reason, detail))

    def discard(self, command_id: str) -> None:
        """Stop waiting for a command, without resolving anything."""
        self._pending.pop(command_id, None)
        self._progress.pop(command_id, None)

    @property
    def in_flight(self) -> int:
        return len(self._pending)


class AgentHub:
    """The control plane's registry of connected agents.

    The internal API the rest of the control plane calls is :meth:`call`,
    plus :meth:`connected`, :meth:`liveness` and :meth:`nodes`. Everything
    higher level — the typed, per-operation façade — is in
    ``spark_pulse.agent.operations``, which is built on top of this and adds
    no transport of its own.
    """

    def __init__(
        self,
        *,
        cluster_id: str,
        epoch: int | None = None,
        default_timeout: float = DEFAULT_COMMAND_TIMEOUT,
        term_source: Callable[[int], int] | None = None,
    ):
        #: With a lease (#284) the term is the lease's: ``term_source(floor)``
        #: raises it above ``floor`` and answers the new one, in place of
        #: ``control_state.next_term``. ``None`` keeps the persisted counter.
        self._term_source = term_source
        #: Answers whether this process may send commands at all. Set in HA to
        #: the lease's ``is_leader``: a command from a fenced leader is never
        #: queued, whatever the agents would later say about its term.
        self.command_gate: Callable[[], bool] | None = None
        if epoch is None:
            epoch = control_state.next_term()
        if epoch < 1:
            raise ValueError(
                f"epoch must be at least 1, got {epoch}: 0 is refused by an agent "
                "that has seen any epoch"
            )
        #: A digest of the CA's public key (``CertificateAuthority.cluster_id``).
        self.cluster_id = cluster_id
        #: The term: persisted and strictly increased on every control-plane
        #: start (``control_state.next_term``), carried on every command. An
        #: agent refuses anything older, so a command from a control plane
        #: that has been replaced cannot act even if it is still in flight.
        self.epoch = epoch
        self._term_lock = threading.Lock()
        #: Nodes whose ``known_epoch`` has already raised the term in this
        #: process; a second raise from one node is refused, so a node that
        #: keeps reporting a higher number cannot ratchet the term.
        self._term_raisers: set[str] = set()
        self.default_timeout = default_timeout
        #: Nodes this process has refused for knowing a higher epoch than ours,
        #: so the warning is logged once per node and not per redial.
        self.epoch_refusals: set[str] = set()
        #: Nodes whose term could not be written, logged once each (apart from
        #: ``epoch_refusals``, which is about the node's epoch).
        self.term_write_failures: set[str] = set()
        self._connections: dict[str, AgentConnection] = {}
        self._listeners: list[Callable[[str, bool], None]] = []

    def raise_term(self, floor: int, node_id: str = "") -> int:
        """Move the term above ``floor`` — a node has obeyed a higher one.

        Done while the sessions are live, so the new term is what the next
        ``Welcome`` and command carry. Each node may do it once per process.
        Raises ``TermFloorRefused`` for a floor above the cap or a node that
        already raised the term; the term is then unchanged.
        """
        # The lock guards the epoch, never the database call: the lease's
        # fenced writers can hold the hub's lock's counterpart (the lease row)
        # while this waits on it. The node's one raise is claimed under the lock
        # before it is released, so a second request from it is refused while
        # the first is in flight; the claim is given back only if the term
        # source refuses, so the node may try again.
        with self._term_lock:
            if floor <= self.epoch:
                return self.epoch
            if node_id and node_id in self._term_raisers:
                raise control_state.TermFloorRefused(
                    f"node {node_id} has already raised this control plane's "
                    "term once since it started"
                )
            base = self.epoch
            if node_id:
                self._term_raisers.add(node_id)
        try:
            if self._term_source is not None:
                new = self._term_source(floor)
            else:
                new = control_state.next_term(floor, base=base)
        except BaseException:
            if node_id:
                with self._term_lock:
                    self._term_raisers.discard(node_id)
            raise
        with self._term_lock:
            self.epoch = max(self.epoch, new)
            if node_id:
                self.term_write_failures.discard(node_id)
            return self.epoch

    def set_epoch(self, epoch: int) -> None:
        """Adopt the lease's term (#284): what the next ``Welcome`` and command carry."""
        with self._term_lock:
            # Monotonic: callbacks can arrive out of order, and an epoch an
            # agent has seen must never be lowered.
            # (The per-node raise record is not touched: a node that has raised
            # the term in this process has used its one raise, whatever the
            # lease does later.)
            self.epoch = max(self.epoch, epoch, 1)

    def close_all(
        self, detail: str = "this control plane is no longer the leader"
    ) -> None:
        """End every agent stream, reporting what was in flight as unknown.

        Called on the event loop when the lease is lost or fenced: the agents
        redial and are told who leads. Does not wait for the streams to drain.
        """
        for connection in list(self._connections.values()):
            connection.abandon(UnreachableReason.DISCONNECTED, detail)

    # ── Membership ───────────────────────────────────────────────────────

    def attach(self, connection: AgentConnection) -> AgentConnection | None:
        """Register a connection, returning the one it displaced, if any.

        A node reconnecting before the control plane noticed the old stream had
        gone is normal — a network blip does exactly this — so the new stream
        wins and the old one is abandoned. Everything in flight on the old
        stream becomes unknown, which it is.
        """
        previous = self._connections.get(connection.node_id)
        self._connections[connection.node_id] = connection
        if previous is not None and previous is not connection:
            previous.abandon(
                UnreachableReason.DISCONNECTED,
                "displaced by a newer connection from the same node",
            )
        self._notify(connection.node_id, True)
        return previous

    def detach(self, connection: AgentConnection) -> None:
        """Remove a connection and fail everything it still held."""
        current = self._connections.get(connection.node_id)
        if current is connection:
            del self._connections[connection.node_id]
        connection.abandon(UnreachableReason.DISCONNECTED, "the agent stream ended")
        self._notify(connection.node_id, False)

    def get(self, node_id: str) -> AgentConnection | None:
        return self._connections.get(node_id)

    def is_connected(self, node_id: str) -> bool:
        return node_id in self._connections

    def connected(self) -> list[str]:
        return sorted(self._connections)

    def nodes(self) -> list[ConnectedNode]:
        return [c.snapshot() for c in self._connections.values()]

    def liveness(self, node_id: str) -> Liveness:
        """Healthy, unknown or dead. A node that never connected is dead."""
        connection = self._connections.get(node_id)
        return connection.liveness() if connection else Liveness.DEAD

    def on_change(self, listener: Callable[[str, bool], None]) -> None:
        """Register ``listener(node_id, connected)``, called on every change."""
        self._listeners.append(listener)

    def _notify(self, node_id: str, connected: bool) -> None:
        for listener in list(self._listeners):
            try:
                listener(node_id, connected)
            except Exception as exc:  # pragma: no cover — a caller's callback
                logger.warning("hub listener raised: %s", exc)

    # ── The internal API ─────────────────────────────────────────────────

    def new_command(self, **op: Any) -> pb.Command:
        """A command with a fresh id and this control plane's epoch."""
        return pb.Command(command_id=str(uuid.uuid4()), epoch=self.epoch, **op)

    async def call(
        self,
        node_id: str,
        command: pb.Command,
        *,
        timeout: float | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> pb.CommandResult:
        """Run one command on one node.

        Returns the :class:`CommandResult` the node sent — which may carry a
        ``failure``, and that is a *definite* failure on a reachable node.

        Raises :class:`NodeUnreachable` when no result arrives, and
        :class:`~spark_pulse.agent.leadership.NotLeader` when this control
        plane may not command at all (the lease gate is closed). There is no
        third thing this can do.
        """
        if self.command_gate is not None and not self.command_gate():
            # Not "the node is unreachable": this process may not command at
            # all, and a deposed leader's deploy work stops on it.
            raise NotLeader("this control plane is not the leader")
        connection = self._connections.get(node_id)
        if connection is None:
            raise NodeUnreachable(
                node_id, UnreachableReason.NOT_CONNECTED, "no agent is connected"
            )
        deadline = self.default_timeout if timeout is None else timeout
        if command.HasField("timeout_seconds"):
            deadline = command.timeout_seconds
        else:
            command.timeout_seconds = deadline
        future = connection.send(command, progress=progress)
        try:
            return await asyncio.wait_for(future, timeout=deadline)
        except asyncio.TimeoutError:
            connection.cancel_command(command.command_id, self.epoch)
            # The command may still be running on the node. That is the point:
            # a deadline bounds our waiting, not the node's working, so the
            # outcome is unknown rather than failed.
            raise NodeUnreachable(
                node_id,
                UnreachableReason.TIMED_OUT,
                f"no result within {deadline:g}s",
            ) from None
        except asyncio.CancelledError:
            connection.cancel_command(command.command_id, self.epoch)
            raise
        finally:
            connection.discard(command.command_id)

    def cancel_command(self, node_id: str, command_id: str) -> None:
        """Ask a node to stop a running command, without giving up on it.

        This is deliberately not the same as cancelling the await. The caller
        still wants the node's answer — a cancelled pull comes back as a
        ``PullCancelled`` *failure*, which is a definite outcome — and
        abandoning the future here would turn that definite outcome into
        "unknown". A node that is not connected has nothing to cancel.
        """
        connection = self._connections.get(node_id)
        if connection is not None:
            connection.cancel_command(command_id, self.epoch)

    async def shutdown(self) -> None:
        """Abandon every connection, reporting every in-flight call unknown."""
        for connection in list(self._connections.values()):
            connection.abandon(
                UnreachableReason.SHUTTING_DOWN, "the control plane is shutting down"
            )
        self._connections.clear()
