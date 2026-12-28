"""Node events: a durable timeline of what the host reported (#254).

Counters (:mod:`host_signals`) say that something happened; an incident needs
to know what, when and to which process. One pipe carries GPU Xid errors, OOM
kills, reclaim stalls and RDMA registration failures, with a container where
one exists, and this module is its control-plane end: the cursor, the store,
the sampler and the read.

The agent is the other half. Its ring (``agent/src/executor/host_events.rs``)
stamps **one ``seq`` and one ``boot_epoch`` on every event, whatever its
source**, so this side holds one cursor per node and neither a helper restart
nor a sensor restart can move it. The protocol is request/response, so the
control plane polls with that cursor.

Load-bearing rules:

* **Stored once, by the source's identity.** Every event carries its source's
  own name, epoch and position (the helper's epoch and its own position, for
  the helper) end to end. The agent's ``seq`` restarts with the agent; the
  source's identity does not, so an agent restart that reads the helper's ring
  again stores nothing twice. What was seen is remembered as a **high-water
  mark** per ``(node, origin, origin_epoch)`` (:class:`NodeEventMark`), not
  inferred from the rows, because retention deletes rows and a deleted row
  must not let its event back in. A source that gives no position (an older
  helper) is matched on ``(origin, kind, time, pid)`` after an agent restart. The cursor is written in the same transaction as the
  rows it covers, so polling twice, or a restart between a poll and the next,
  repeats nothing and drops nothing. A write that fails advances nothing: the
  next poll asks for the same events again.
* **An epoch change is not an error.** The cursor names the epoch it was taken
  under; the agent answers a cursor from another epoch from its oldest event.
* **A gap is a row, and it has a reason.** A source that lost events (the
  helper restarted, or its ring wrapped past the agent's position) says so as
  an **event of its own** in the agent's ring: it has its own ``seq``, is
  delivered and acknowledged like any other, so a gap-only answer moves the
  cursor, a failed store reads it again, and two losses are two rows. This side
  adds the two the agent cannot see itself: the agent's own ring dropping
  events before they were read, and the agent moving to a new ``boot_epoch``
  while this side held a position in the old one. A row's ``detail.reason`` is
  ``overflow``, ``source_restart`` or ``agent_restart``; the page says events
  were missed rather than hiding it.
* **Unreachable is not empty.** A node that cannot be asked stores nothing,
  and the read says ``reachable: false`` with the reason, so the page can say
  "not reachable" instead of "no events".
* **Not watching is not quiet either** (#317). Every answer says, per source
  that can, whether it is watching (``HostEvents.sources``; the GPU sensor,
  ``sensor``, today), and the read carries the last answer as ``sources``:
  a sensor that is down, or a driver that refused the Xid registration, is
  ``available: false`` with the agent's reason. An agent older than the field
  says nothing, which is unknown (``None``), never available.
* **Recording never fails the poll,** and retention is the deployment event
  log's: at most :data:`MAX_PER_NODE` rows per node, nothing older than
  :data:`RETENTION_DAYS`, both applied on write.

Doctor history (#272) is a separate table; the node page merges the two lists
when it wants one timeline.

Real-only, like :mod:`event_log`: a table and a thread that reaches every node
through the agent switch, the same code in both modes.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import (
    BigInteger,
    Float,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    delete,
    func,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.tools import leadership
from spark_pulse.logging_setup import warn_once
from spark_pulse.agent.errors import agent_too_old
from spark_pulse import tools
from spark_pulse.db import Base, session_scope
from spark_pulse.tools import host_signals

logger = logging.getLogger(__name__)

#: Rows kept per node, oldest dropped first.
MAX_PER_NODE = 1000

#: How long a row is kept, whatever the count.
RETENTION_DAYS = 30

#: Sweep cadence, per process (the deployment log's reasoning applies).
AGE_SWEEP_INTERVAL = 300.0

DEFAULT_LIMIT = 200
MAX_LIMIT = 1000

#: The cadence of host signals (#253): the same loop interval.
POLL_INTERVAL_SECONDS = host_signals.SAMPLE_INTERVAL_SECONDS

#: Pages one poll drains, so a flood cannot hold a tick for ever.
MAX_PAGES = 5
PAGE = 200

#: An agent that does not know the op is asked again once a minute.
OLD_AGENT_BACKOFF_SECONDS = 60.0

#: The kind of the row that says events were missed.
GAP_KIND = "gap"

#: Why a gap row exists (``detail.reason``).
REASON_OVERFLOW = "overflow"
REASON_SOURCE_RESTART = "source_restart"
REASON_AGENT_RESTART = "agent_restart"

REASON_UNREACHABLE = "unreachable"
REASON_AGENT_OLD = "agent_old"
REASON_NO_POLL = "no_poll"
REASON_STORE_FAILED = "store_failed"

#: Nodes removed while a poll of them may be in flight: a write for one is
#: dropped, so a removed node's timeline is not resurrected by a late answer.
#: A node seen in the registry again is let back in.
#: Node id -> the forget generation that removed it. ``_write_lock`` makes the
#: check-and-write of :func:`record` and the delete of :func:`forget` one
#: step each, so neither can interleave with the other.
_forgotten: dict[str, int] = {}
_forget_generation = 0
_write_lock = threading.RLock()

_sweep_lock = threading.Lock()
_last_sweep = 0.0


def _now() -> float:
    """The clock, as a module hook so a test moves it without touching ``time``."""
    return time.time()


class NodeEventRow(Base):
    """One event the node reported, or a marker that some were missed.

    ``id`` is the arrival order, which is the timeline and what the read pages
    by: two events in the same millisecond have no ties. An event is unique on
    its **source's** identity ``(node_id, origin, origin_epoch, origin_seq)``,
    which an agent restart does not change. A gap the agent recorded carries
    the identity of the loss (origin ``helper:gap``, the position it happened
    at); one this side records has none (``NULL``s do not collide).
    ``boot_epoch`` and ``seq`` are the agent's own position, kept for reading.
    ``run_id`` is a cache of the container's run, filled only once it is known:
    empty means "not resolved", never "no run" (the read resolves it).
    """

    __tablename__ = "node_events"
    __table_args__ = (
        UniqueConstraint(
            "node_id",
            "origin",
            "origin_epoch",
            "origin_seq",
            name="uq_node_events_origin",
        ),
        Index("ix_node_events_node_id_id", "node_id", "id"),
        # SQLite would otherwise reuse the id of the newest deleted row, and a
        # reader holding a ``before_id`` cursor or a list keyed by id would
        # see a new event as an old one.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    # No index of its own: ``ix_node_events_node_id_id`` leads with it.
    node_id: Mapped[str] = mapped_column(String(128))
    boot_epoch: Mapped[int] = mapped_column(BigInteger, default=0)
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: The source the agent read it from (``helper``) and that source's own
    #: epoch and position.
    origin: Mapped[str] = mapped_column(String(32), default="")
    origin_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    origin_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: ``gpu.xid`` and the like: a short stable string, never a sentence.
    kind: Mapped[str] = mapped_column(String(64), default="", index=True)
    #: A label (``sensor`` or ``helper``); never part of a key.
    source: Mapped[str] = mapped_column(String(32), default="")
    severity: Mapped[int] = mapped_column(Integer, default=0)
    pid: Mapped[int] = mapped_column(Integer, default=0)
    comm: Mapped[str] = mapped_column(String(64), default="")
    container_id: Mapped[str] = mapped_column(String(128), default="")
    #: The run that container belongs to, when this control plane started it.
    run_id: Mapped[str] = mapped_column(String(128), default="")
    cgroup_id: Mapped[int] = mapped_column(BigInteger, default=0)
    #: ``HostEvent.detail`` as JSON.
    detail: Mapped[str] = mapped_column(Text, default="{}")
    #: The event's own time, epoch milliseconds (what the page renders).
    time_unix_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    #: When this control plane stored it, epoch seconds (what retention reads).
    recorded_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)


class ContainerRunRow(Base):
    """Which run a container was created for, written when it is created.

    The docker lifecycle learns each rank's container id at create; this keeps
    it, so an event about a container that has since been removed (an
    OOM-killed engine, a finished run) still links to its run. The live
    container listing is only a fallback for containers made before this
    existed or by something else. Keyed by the 12-character id the events and
    ``docker ps`` use.
    """

    __tablename__ = "container_runs"

    container_id: Mapped[str] = mapped_column(String(12), primary_key=True)
    deployment_id: Mapped[str] = mapped_column(String(128), index=True)
    recorded_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)


def note_container(container_id: str, deployment_id: str) -> None:
    """Remember that this container belongs to this run. Never raises: a note
    that cannot be written must not fail a deploy."""
    short = (container_id or "")[:12]
    if not short or not deployment_id:
        return
    try:
        with session_scope() as db:
            row = db.get(ContainerRunRow, short)
            if row is None:
                db.add(
                    ContainerRunRow(
                        container_id=short,
                        deployment_id=deployment_id,
                        recorded_at=_now(),
                    )
                )
            else:
                row.deployment_id = deployment_id
                row.recorded_at = _now()
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not note the run of container %s: %s", short, exc)


def runs_of(container_ids: Any) -> dict[str, str]:
    """Run id by 12-character container id, for the ones this control plane
    created. Empty on any failure."""
    wanted = {c[:12] for c in container_ids if c}
    if not wanted:
        return {}
    try:
        with session_scope() as db:
            rows = db.execute(
                select(ContainerRunRow).where(ContainerRunRow.container_id.in_(wanted))
            ).scalars()
            return {r.container_id: r.deployment_id for r in rows}
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not read container runs: %s", exc)
        return {}


class NodeEventCursor(Base):
    """Where each node's ring was last read to."""

    __tablename__ = "node_event_cursors"

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    boot_epoch: Mapped[int] = mapped_column(BigInteger, default=0)
    seq: Mapped[int] = mapped_column(BigInteger, default=0)


class NodeEventMark(Base):
    """The highest source position stored for one source of one node.

    Kept apart from the rows so that trimming the timeline never reopens the
    door to an event already seen: an agent restart that reads the helper's
    ring again is skipped at or below this, whether or not its row survives.
    """

    __tablename__ = "node_event_marks"

    node_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    origin: Mapped[str] = mapped_column(String(32), primary_key=True)
    origin_epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    max_seq: Mapped[int] = mapped_column(BigInteger, default=0)


#: Source epochs remembered per node and origin; older ones are dropped.
MARK_EPOCHS_KEPT = 8


def cursor_of(node_id: str) -> tuple[int, int]:
    """``(boot_epoch, seq)`` this node was last read to; ``(0, 0)`` for none."""
    try:
        with session_scope() as db:
            row = db.get(NodeEventCursor, node_id)
            return (int(row.boot_epoch), int(row.seq)) if row else (0, 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not read the event cursor of %s: %s", node_id, exc)
        return (0, 0)


def _row_of(node_id: str, stamped: Any, run_id: str, now: float) -> NodeEventRow:
    event = stamped.event
    return NodeEventRow(
        node_id=node_id,
        seq=int(stamped.seq),
        origin=stamped.source[:32],
        origin_epoch=int(stamped.source_epoch) if stamped.source_seq else None,
        origin_seq=int(stamped.source_seq) or None,
        kind=event.kind[:64],
        source=event.source[:32],
        severity=int(event.severity),
        pid=int(event.pid),
        comm=event.comm[:64],
        container_id=event.container_id[:128],
        run_id=run_id,
        cgroup_id=int(event.cgroup_id),
        detail=json.dumps(dict(event.detail), sort_keys=True),
        time_unix_ms=int(event.time_unix_ms),
        recorded_at=now,
    )


def _gap_row(node_id: str, boot_epoch: int, reason: str, now: float) -> NodeEventRow:
    return NodeEventRow(
        node_id=node_id,
        boot_epoch=boot_epoch,
        seq=None,
        kind=GAP_KIND,
        source="agent",
        detail=json.dumps({"reason": reason}),
        time_unix_ms=int(now * 1000),
        recorded_at=now,
    )


#: What :func:`record` returns for an answer dropped because its node was
#: removed: neither rows written nor a failed store.
FORGOTTEN = -2


def record(node_id: str, answer: Any, owners: dict[str, str] | None = None) -> int:
    """Store one ``HostEvents`` answer and move the cursor. Returns the number
    of rows written, or ``-1`` when the write failed (and nothing moved).

    Never raises: a timeline that cannot be written must not become a poll that
    cannot be made. ``owners`` maps a container id (any prefix length up to 12)
    to the run that container belongs to.
    """
    owners = owners or {}
    now = _now()
    with _write_lock:
        if node_id in _forgotten:
            return FORGOTTEN  # removed while this answer was on its way
        written = _store(node_id, answer, owners, now)
    if written < 0:
        return -1
    try:
        trim(node_id)
        sweep_if_due()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("could not apply node event retention for %s: %s", node_id, exc)
    return written


#: The host events that are about a run's own container and say something an
#: operator reading the run needs (#258): the kernel killed it, stalled it, or
#: refused to register its memory with the fabric.
RUN_EVENT_KINDS = frozenset(
    {
        "mem.oom_kill",
        "mem.reclaim_stall",
        "net.rdma_reg_mr_failed",
        "mem.guard_stop",
        "mem.guard_kill",
    }
)

#: What a node's memory guard says when it acted on one of our containers: it
#: asked the engine to exit, or killed the container.
GUARD_STOP_KIND = "mem.guard_stop"
GUARD_KILL_KIND = "mem.guard_kill"


def run_event_message(kind: str, comm: str, pid: int, detail: dict[str, str]) -> str:
    """One line for the run's timeline; the structured fields stay on the node
    event. English, like every other deployment event message."""
    who = f"{comm or 'a process'} (pid {pid})" if pid else (comm or "a process")
    if kind == "mem.oom_kill":
        return f"The kernel's OOM killer killed {who}"
    if kind == "mem.reclaim_stall":
        ms = detail.get("duration_ms", "")
        what = "compaction" if detail.get("kind") == "compaction" else "direct reclaim"
        return f"{who} stalled in {what}" + (f" for {ms} ms" if ms else "")
    if kind == "net.rdma_reg_mr_failed":
        name = detail.get("errno_name") or detail.get("errno") or "an error"
        return f"RDMA memory registration failed for {who}: {name}"
    if kind in (GUARD_STOP_KIND, GUARD_KILL_KIND):
        what = "killed" if kind == GUARD_KILL_KIND else "asked to exit"
        name = detail.get("container_name") or "a container"
        if detail.get("outcome") == "no_target":
            return f"The memory guard found nothing of ours to stop ({who} is the biggest user)"
        return f"The memory guard {what}: {name}"
    return f"{kind}: {who}"


def _gib(value: Any) -> str:
    try:
        return f"{int(value) / 2**30:.1f} GiB"
    except (TypeError, ValueError):
        return "an unknown amount"


def guard_stop_message(
    node: str, detail: dict[str, str], params: dict[str, Any] | None = None
) -> str:
    """What a run's error says when a node's memory guard stopped it: what the
    guard saw, what the run held, and what to change. Plain words, with the
    numbers, in the operator's terms (a run, a node)."""
    held = int(detail.get("held_bytes") or 0)
    total = int(detail.get("total_bytes") or 0)
    floor = int(detail.get("floor_bytes") or 0)
    seen = f"{_gib(detail.get('avail_bytes'))} left of {_gib(total)}"
    psi = detail.get("psi_full_avg10")
    if psi:
        seen += f", the node stalled {psi}% of the time on memory"
    if detail.get("why") == "falling_fast":
        seen += ", and it was falling fast while the run loaded"
    parts = [
        f"The memory guard on {node} stopped this run before the node froze "
        f"({seen}).",
        f"Its container {detail.get('container_name') or 'a container'} held "
        f"{_gib(held)}"
        + (" and was still loading." if detail.get("loading") == "true" else "."),
        (
            "The engine could not be asked to exit, so it was killed (SIGKILL)."
            if detail.get("signal") == "SIGKILL"
            else "The engine was asked to exit (SIGTERM)."
        ),
    ]
    # What to change: the run's own memory setting when it has one, lowered by
    # what the node needed back, else the plain advice.
    current = (params or {}).get("gpu_memory_utilization")
    margin = 2 * floor
    if held > margin and isinstance(current, (int, float)) and 0 < current <= 1:
        lowered = max(0.1, round(float(current) * (held - margin) / held, 2))
        parts.append(
            f"Lower gpu_memory_utilization to {lowered} (it held {_gib(held)}) "
            f"or stop what else runs on {node}."
        )
    else:
        parts.append(
            f"Give it less memory (it held {_gib(held)}) or stop what else runs "
            f"on {node}."
        )
    return " ".join(parts)


def guard_kill_message(detail: dict[str, str]) -> str:
    """The SIGKILL, and what was seen afterwards: the outcome is what the guard
    observed (the container's processes gone or not), never what it sent."""
    why = {
        "under_half_gib": "less than 0.5 GiB was left",
        "stalled_on_memory": "the node was stalled on memory",
        "did_not_exit": "it did not exit in time",
        "still_falling": "memory kept falling",
    }.get(detail.get("why", ""), "it did not exit")
    if detail.get("outcome") == "not_exited":
        return (
            f"It was then killed (SIGKILL), because {why}, and its processes "
            "were still there ten seconds later."
        )
    return f"It was then killed (SIGKILL), because {why}, and it exited."


#: Stalls of one run in one container are one timeline entry a minute: a run
#: that spends an hour in reclaim would otherwise write hundreds of lines.
STALL_COLLAPSE_SECONDS = 60
_stall_buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}
_stall_lock = threading.Lock()


def _collect_stall(node_id: str, row: NodeEventRow, detail: dict[str, str]) -> None:
    minute = int(row.time_unix_ms // 1000 // STALL_COLLAPSE_SECONDS)
    key = (row.run_id, row.container_id[:12], node_id, detail.get("kind", "reclaim"))
    try:
        ms = int(detail.get("duration_ms") or 0)
    except ValueError:
        ms = 0
    with _stall_lock:
        bucket = _stall_buckets.get(key)
        if bucket is None or bucket["minute"] != minute:
            if bucket is not None:
                _flush_bucket(key, bucket)
            bucket = _stall_buckets[key] = {
                "minute": minute,
                "count": 0,
                "max_ms": 0,
                "comm": row.comm,
                "pid": int(row.pid),
                "severity": int(row.severity),
                "time_unix_ms": int(row.time_unix_ms),
            }
        bucket["count"] += 1
        if ms >= bucket["max_ms"]:
            bucket["max_ms"] = ms
            bucket["comm"], bucket["pid"] = row.comm, int(row.pid)


def _flush_bucket(key: tuple[str, str, str, str], bucket: dict[str, Any]) -> None:
    from spark_pulse import tools
    from spark_pulse.tools.events import EventType

    run_id, container, node_id, kind = key
    what = "compaction" if kind == "compaction" else "direct reclaim"
    who = bucket["comm"] or "a process"
    times = "once" if bucket["count"] == 1 else f"{bucket['count']} times"
    message = f"{who} stalled in {what} {times} (longest {bucket['max_ms']} ms)"
    try:
        tools.native_runtime.publish_event(
            EventType.HOST_STALL,
            run_id,
            message,
            {
                "node": node_id,
                "kind": "mem.reclaim_stall",
                "container_id": container,
                "severity": bucket["severity"],
                "count": bucket["count"],
                "max_duration_ms": bucket["max_ms"],
                "detail": {"kind": kind, "count": str(bucket["count"])},
                "time_unix_ms": bucket["time_unix_ms"],
            },
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not publish a stall summary: %s", exc)


def flush_stalls(now: float | None = None) -> int:
    """Publish the stall summaries whose minute is over. Returns how many."""
    current = int((now if now is not None else time.time()) // STALL_COLLAPSE_SECONDS)
    done: list[tuple[tuple[str, str, str, str], dict[str, Any]]] = []
    with _stall_lock:
        for key, bucket in list(_stall_buckets.items()):
            if bucket["minute"] < current:
                done.append((key, _stall_buckets.pop(key)))
    for key, bucket in done:
        _flush_bucket(key, bucket)
    return len(done)


def _engine_names(record: dict[str, Any] | None) -> set[str]:
    """Lower-case program names of a run's engine, from its ranks' serve
    patterns (``vllm``, ``sglang``, ``llama-server``…)."""
    from spark_pulse.tools.backends.docker import state

    names: set[str] = set()
    for entry in state.rank_entries(record or {}):
        for pattern in entry.get("serve_patterns") or []:
            name = os.path.splitext(os.path.basename(str(pattern)))[0].lower()
            if name and name != "launch":
                names.add(name)
    return names


def victim_is_engine(
    run_id: str, comm: str, detail: dict[str, str], record: dict[str, Any] | None = None
) -> bool:
    """Whether the process a host event is about is the run's engine, or is the
    container's PID 1 (its keepalive), and not something else in the container
    (an exec'd probe, a shell). Only those end a run.

    PID 1 is read from the namespace pid the helper saw (``ns_pid``). The engine
    is a process whose name carries one of the run's serve program names; a
    record with none to compare (a shell-launched command) cannot be told apart
    and is allowed.
    """
    if detail.get("ns_pid") == "1":
        return True
    from spark_pulse.tools.backends.docker import state

    record = record if record is not None else state.get_deployment(run_id)
    names = _engine_names(record)
    if not names:
        return True
    lowered = (comm or "").lower()
    return bool(lowered) and any(n in lowered or lowered in n for n in names)


def cause_applies(event_s: float, failed_at: float) -> bool:
    """A host event explains a failure only if it came at or before it and not
    more than :data:`FAILURE_WINDOW_SECONDS` earlier."""
    return failed_at - FAILURE_WINDOW_SECONDS <= event_s <= failed_at


def annotate_failed_run(
    run_id: str,
    cause: str,
    event_s: float,
    comm: str = "",
    detail: dict[str, str] | None = None,
    kind: str = "mem.oom_kill",
) -> bool:
    """Add the ``Host event:`` line to a run that already failed (#258).

    The kill is often read from the node after the record has gone to ``error``
    (the engine exited, the reconciler said so, and the helper's ring came a poll
    later). When the event came at or before the failure, within
    :data:`FAILURE_WINDOW_SECONDS` of it, and was the engine's or the container's
    PID 1, the cause goes onto the record's ``error_message``: one update of that
    field, no state change, once. A follow-up ``deployment_error`` event carries
    the same text so the stream and the record agree.
    """
    from spark_pulse import tools
    from spark_pulse.tools.backends.docker import state
    from spark_pulse.tools.events import EventType

    current = state.get_deployment(run_id)
    if current is None:
        return False
    # A registration failure names no victim to compare; a kill does.
    if kind == "mem.oom_kill" and not victim_is_engine(
        run_id, comm, detail or {}, current
    ):
        return False

    def _fits(record: dict[str, Any]) -> bool:
        if record.get("status") != "error":
            return False
        if "Host event:" in str(record.get("error_message") or ""):
            return False
        try:
            failed_at = datetime.fromisoformat(
                str(record.get("stopped_at") or "")
            ).timestamp()
        except ValueError:
            return False
        return cause_applies(event_s, failed_at)

    if not _fits(current):
        return False
    text = f"Host event: {cause}\n{str(current.get('error_message') or '')}".rstrip()
    updated = state._update_record(run_id, only_if=_fits, error_message=text)
    if updated is None:
        return False
    try:
        tools.native_runtime.publish_event(EventType.DEPLOYMENT_ERROR, run_id, text)
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not publish the host cause for %s: %s", run_id, exc)
    return True


def _publish_for_runs(node_id: str, attributed: list[NodeEventRow]) -> None:
    """Put each newly stored, run-attributed host event on its run's timeline.

    Called after the store committed, and only for rows that were new in it, so
    an event read twice from the helper is published once. A failure here is
    logged and dropped: the node's record is the truth, the timeline a view.
    """
    from spark_pulse import tools
    from spark_pulse.tools.events import HOST_TYPE_OF_KIND, EventType

    for row in attributed:
        try:
            detail = json.loads(row.detail or "{}")
            if row.kind == "mem.reclaim_stall":
                _collect_stall(node_id, row, detail)
                continue
            message = run_event_message(row.kind, row.comm, int(row.pid), detail)
            if row.kind in (GUARD_STOP_KIND, GUARD_KILL_KIND):
                _settle_guard_stop(node_id, row, detail)
            if row.kind in CAUSE_KINDS:
                annotate_failed_run(
                    row.run_id,
                    f"{message} on {node_id}",
                    int(row.time_unix_ms) / 1000.0,
                    row.comm,
                    detail,
                    row.kind,
                )
            tools.native_runtime.publish_event(
                HOST_TYPE_OF_KIND.get(row.kind, EventType.HOST_EVENT),
                row.run_id,
                message,
                {
                    "node": node_id,
                    "kind": row.kind,
                    "pid": int(row.pid),
                    "comm": row.comm,
                    "container_id": row.container_id,
                    "severity": int(row.severity),
                    "detail": detail,
                    "time_unix_ms": int(row.time_unix_ms),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not publish host event %s: %s", row.kind, exc)


def _spawn(target: Any, *args: Any) -> None:
    """Run ``target`` off the poll that found the event: settling a run asks
    its nodes, and the poll must go on. Tests run it inline."""
    threading.Thread(target=target, args=args, daemon=True).start()


def _settle_guard_stop(node_id: str, row: NodeEventRow, detail: dict[str, str]) -> None:
    """A node's guard stopped one of a run's containers: the run goes to
    ``error`` and its gang comes down, with nothing to restart it. Only a
    signal that was delivered counts; a guard that found nothing of ours to
    stop, or whose SIGTERM reached nothing, leaves the run as it is (the
    event on the node says what it saw).

    The event names the container it stopped. It settles the run only if that
    container is one the run has *now* (``lifecycle.guard_stopped`` checks the
    name, which carries the generation): a late or repeated event for a run
    that was replaced is an event and nothing more."""
    killed = row.kind == GUARD_KILL_KIND
    if detail.get("outcome") not in (("exited", "not_exited") if killed else ("sent",)):
        return
    container = detail.get("container_name", "")
    if not container:
        return
    run_id = row.run_id or detail.get("deployment", "")
    if not run_id:
        return
    from spark_pulse import tools

    record = tools.deployment_records.get(run_id) or {}
    message = guard_kill_message(detail) if killed else ""
    if killed and not (
        record.get("status") == "error"
        and "memory guard" in str(record.get("error_message") or "")
    ):
        # The SIGTERM was never delivered (the guard said it could not write
        # it), so nothing settled the run, and the kill is the first word the
        # control plane has: it settles the run, with the whole account.
        message = (
            f"{guard_stop_message(node_id, detail, record.get('params'))} {message}"
        )
        killed = False
    elif not killed:
        message = guard_stop_message(node_id, detail, record.get("params"))

    def settle() -> None:
        from spark_pulse import tools

        try:
            tools.deploy_dispatch.guard_stopped(
                run_id, message, killed=killed, container=container
            )
        except Exception as exc:  # noqa: BLE001 — the event on the node stands
            logger.warning(
                "could not settle %s after the memory guard: %s", run_id, exc
            )

    _spawn(settle)


#: How far before a failure a host event may be and still be its cause (#258):
#: one minute, and never after it.
FAILURE_WINDOW_SECONDS = 60.0
#: The kinds that explain a failure, as opposed to a stall that merely slowed it.
CAUSE_KINDS = ("mem.oom_kill", "net.rdma_reg_mr_failed")


def failure_cause(run_id: str, now: float | None = None) -> str:
    """One line naming the host event that killed ``run_id``, or ``""``.

    Read from the node events already stored and attributed to the run: the
    newest OOM kill (of its engine or its PID 1) or RDMA registration failure
    that happened at or before ``now`` and within :data:`FAILURE_WINDOW_SECONDS`
    of it. Never raises, and says nothing when there is nothing to say.
    """
    if not run_id:
        return ""
    failed_at = now if now is not None else time.time()
    try:
        from spark_pulse.tools.backends.docker import state

        record = state.get_deployment(run_id)
        with session_scope() as db:
            rows = (
                db.execute(
                    select(NodeEventRow)
                    .where(
                        NodeEventRow.run_id == run_id,
                        NodeEventRow.kind.in_(CAUSE_KINDS),
                    )
                    .order_by(NodeEventRow.id.desc())
                    .limit(20)
                )
                .scalars()
                .all()
            )
            for row in rows:
                if not cause_applies(int(row.time_unix_ms) / 1000.0, failed_at):
                    continue
                detail = json.loads(row.detail or "{}")
                if row.kind == "mem.oom_kill" and not victim_is_engine(
                    run_id, row.comm, detail, record
                ):
                    continue
                message = run_event_message(row.kind, row.comm, int(row.pid), detail)
                return f"{message} on {row.node_id}"
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not read the host cause for %s: %s", run_id, exc)
    return ""


def _store(node_id: str, answer: Any, owners: dict[str, str], now: float) -> int:
    written, attributed = _store_rows(node_id, answer, owners, now)
    if attributed:
        _publish_for_runs(node_id, attributed)
    flush_stalls(now)
    return written


def _store_rows(
    node_id: str, answer: Any, owners: dict[str, str], now: float
) -> tuple[int, list[NodeEventRow]]:
    attributed: list[NodeEventRow] = []
    try:
        with session_scope() as db:
            cursor = db.get(NodeEventCursor, node_id)
            held_epoch = int(cursor.boot_epoch) if cursor else 0
            held_seq = int(cursor.seq) if cursor else 0
            written = 0
            # An answer from another epoch is a new ring: its seqs start over.
            same_epoch = held_epoch == int(answer.boot_epoch)
            # Moving to a new agent epoch from one this side held (whatever the
            # position, a cursor of 0 included: the old ring may have held
            # events that were never read).
            restarted = held_epoch != 0 and not same_epoch
            # The agent's own ring dropping events, or the agent itself having
            # restarted: the two losses only this side can see. A source's own
            # loss arrives as an event.
            if restarted or answer.gap:
                reason = REASON_AGENT_RESTART if restarted else REASON_OVERFLOW
                db.add(_gap_row(node_id, int(answer.boot_epoch), reason, now))
                written += 1
            cutoff_ms = int((now - RETENTION_DAYS * 86400) * 1000)
            # What was seen before this answer, per source and epoch; an event
            # is skipped against this snapshot, and the marks move after it.
            seen_before: dict[tuple[str, int], int] = {}
            advanced: dict[tuple[str, int], int] = {}
            for stamped in answer.events:
                if same_epoch and stamped.seq <= held_seq:
                    continue  # already stored
                key = (stamped.source, int(stamped.source_epoch))
                if stamped.source_seq:
                    if key not in seen_before:
                        mark = db.get(NodeEventMark, (node_id, *key))
                        seen_before[key] = int(mark.max_seq) if mark else 0
                    if int(stamped.source_seq) <= seen_before[key]:
                        continue  # the same event, read again from its source
                    advanced[key] = max(advanced.get(key, 0), int(stamped.source_seq))
                elif (
                    not same_epoch
                    and db.execute(
                        select(NodeEventRow.id).where(
                            NodeEventRow.node_id == node_id,
                            NodeEventRow.origin == stamped.source,
                            NodeEventRow.kind == stamped.event.kind,
                            NodeEventRow.time_unix_ms
                            == int(stamped.event.time_unix_ms),
                            NodeEventRow.pid == int(stamped.event.pid),
                        )
                    ).first()
                ):
                    continue  # a source with no positions, read again
                if 0 < stamped.event.time_unix_ms < cutoff_ms:
                    continue  # older than anything kept
                # Stored only when found: an empty answer is "not resolved yet".
                row = _row_of(
                    node_id,
                    stamped,
                    owners.get(stamped.event.container_id[:12], ""),
                    now,
                )
                row.boot_epoch = int(answer.boot_epoch)
                db.add(row)
                written += 1
                if row.run_id and row.kind in RUN_EVENT_KINDS:
                    attributed.append(row)
            for (origin, epoch), top in advanced.items():
                mark = db.get(NodeEventMark, (node_id, origin, epoch))
                if mark is None:
                    db.add(
                        NodeEventMark(
                            node_id=node_id,
                            origin=origin,
                            origin_epoch=epoch,
                            max_seq=top,
                        )
                    )
                else:
                    mark.max_seq = max(int(mark.max_seq), top)
            db.flush()
            _prune_marks(db, node_id, {origin for origin, _ in advanced})
            if cursor is None:
                cursor = NodeEventCursor(node_id=node_id)
                db.add(cursor)
            cursor.boot_epoch = int(answer.boot_epoch)
            cursor.seq = int(answer.next_seq)
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not record node events for %s: %s", node_id, exc)
        return -1, []
    return written, attributed


def _prune_marks(db: Any, node_id: str, origins: set[str]) -> None:
    """Keep the :data:`MARK_EPOCHS_KEPT` newest source epochs of each origin."""
    for origin in origins:
        epochs = (
            db.execute(
                select(NodeEventMark.origin_epoch)
                .where(
                    NodeEventMark.node_id == node_id,
                    NodeEventMark.origin == origin,
                )
                .order_by(NodeEventMark.origin_epoch.desc())
            )
            .scalars()
            .all()
        )
        for old in epochs[MARK_EPOCHS_KEPT:]:
            db.execute(
                delete(NodeEventMark).where(
                    NodeEventMark.node_id == node_id,
                    NodeEventMark.origin == origin,
                    NodeEventMark.origin_epoch == old,
                )
            )


def trim(node_id: str) -> int:
    """Drop this node's oldest rows beyond :data:`MAX_PER_NODE`."""
    with session_scope() as db:
        held = (
            db.execute(
                select(func.count())
                .select_from(NodeEventRow)
                .where(NodeEventRow.node_id == node_id)
            ).scalar()
            or 0
        )
        excess = held - MAX_PER_NODE
        if excess <= 0:
            return 0
        doomed = (
            db.execute(
                select(NodeEventRow.id)
                .where(NodeEventRow.node_id == node_id)
                .order_by(NodeEventRow.id.asc())
                .limit(excess)
            )
            .scalars()
            .all()
        )
        db.execute(delete(NodeEventRow).where(NodeEventRow.id.in_(doomed)))
        return len(doomed)


def sweep(now: float | None = None) -> int:
    """Drop every row older than :data:`RETENTION_DAYS`."""
    cutoff = (_now() if now is None else now) - RETENTION_DAYS * 86400
    with session_scope() as db:
        doomed = (
            db.execute(select(NodeEventRow.id).where(NodeEventRow.recorded_at < cutoff))
            .scalars()
            .all()
        )
        db.execute(delete(ContainerRunRow).where(ContainerRunRow.recorded_at < cutoff))
        if not doomed:
            return 0
        db.execute(delete(NodeEventRow).where(NodeEventRow.id.in_(doomed)))
        return len(doomed)


def sweep_if_due(now: float | None = None) -> int:
    global _last_sweep
    moment = _now() if now is None else now
    with _sweep_lock:
        if _last_sweep and moment - _last_sweep < AGE_SWEEP_INTERVAL:
            return 0
        _last_sweep = moment
    return sweep(moment)


def forget(node_id: str) -> int:
    """Drop a node's timeline and cursor, for when the node itself is removed."""
    global _forget_generation
    with _write_lock:
        _forget_generation += 1
        _forgotten[node_id] = _forget_generation
        with session_scope() as db:
            result = db.execute(
                delete(NodeEventRow).where(NodeEventRow.node_id == node_id)
            )
            db.execute(
                delete(NodeEventCursor).where(NodeEventCursor.node_id == node_id)
            )
            db.execute(delete(NodeEventMark).where(NodeEventMark.node_id == node_id))
            removed = int(result.rowcount or 0)
    with _attr_lock:
        for key in [k for k in list(_negative) if k[0] == node_id]:
            _negative.pop(key, None)
        _hung.pop(node_id, None)
    with _sampler_lock:
        sampler = _sampler
    if sampler is not None:
        sampler.forget(node_id)
    return removed


def _usable_ms(time_unix_ms: int, recorded_at: float) -> int:
    """The event's own time when it is a real one, else when it was stored.

    A source that stamped nothing (0) or something no calendar holds must not
    become a read that fails: the arrival time is the honest fallback.
    """
    ms = int(time_unix_ms or 0)
    if 0 < ms < 253_402_300_799_000:  # before year 9999
        return ms
    return int(float(recorded_at or 0) * 1000)


def _iso(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return datetime.fromtimestamp(0, tz=timezone.utc).isoformat()


def frame_of(row: NodeEventRow) -> dict[str, Any]:
    try:
        detail = json.loads(row.detail or "{}")
    except ValueError:
        detail = {}
    when_ms = _usable_ms(row.time_unix_ms, row.recorded_at)
    return {
        "id": row.id,
        "node_id": row.node_id,
        "boot_epoch": row.boot_epoch,
        "seq": row.seq,
        "kind": row.kind,
        "source": row.source,
        "severity": row.severity,
        "pid": row.pid,
        "comm": row.comm,
        "container_id": row.container_id,
        "run_id": row.run_id,
        "detail": detail if isinstance(detail, dict) else {},
        "time_unix_ms": when_ms,
        "timestamp": _iso(when_ms),
        "gap": row.kind == GAP_KIND,
    }


#: The longest the read waits for a node to say which containers are ours.
ATTRIBUTION_TIMEOUT_SECONDS = 2.0

#: A node that did not answer in time is not asked again for this long, so a
#: node that hangs costs one timeout, not one per read, and cannot hold the
#: pool.
HUNG_NODE_BACKOFF_SECONDS = 30.0

#: A container a *successful* listing did not claim is not asked about again
#: for this long.
NEGATIVE_TTL_SECONDS = 600.0

#: Negative entries kept; expired ones are pruned first, then the oldest.
NEGATIVE_MAX = 4096

#: One lock for both tables: the read runs on request threads and ``forget``
#: on another. Iteration is always over a copy.
_attr_lock = threading.Lock()
_negative: dict[tuple[str, str], float] = {}
_hung: dict[str, float] = {}
_attribution_pool = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="node-events-attribute"
)


def _remember_unclaimed(node_id: str, container: str, now: float) -> None:
    with _attr_lock:
        _negative[(node_id, container)] = now + NEGATIVE_TTL_SECONDS
        if len(_negative) > NEGATIVE_MAX:
            for key in [k for k, until in list(_negative.items()) if until <= now]:
                _negative.pop(key, None)
            while len(_negative) > NEGATIVE_MAX:
                _negative.pop(min(list(_negative), key=_negative.get), None)


def _ask_owners(owners_of: Any, node_id: str, now: float) -> dict[str, str] | None:
    """``owners_of()`` within :data:`ATTRIBUTION_TIMEOUT_SECONDS`.

    ``None`` is "not known": the call raised, returned ``None``, timed out, or
    the node is inside its hung backoff. Only a dict is a listing, and only a
    listing may say a container is unclaimed. The read is an HTTP request: a
    node that does not answer costs it seconds at most, once per backoff.
    """
    with _attr_lock:
        if _hung.get(node_id, 0.0) > now:
            return None
    future = _attribution_pool.submit(owners_of)
    try:
        listing = future.result(timeout=ATTRIBUTION_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 — a timeout, or anything the node said
        future.cancel()
        with _attr_lock:
            _hung[node_id] = now + HUNG_NODE_BACKOFF_SECONDS
        logger.debug("node events: could not attribute containers: %s", exc)
        return None
    return listing if isinstance(listing, dict) else None


def _attribute(
    frames: list[dict[str, Any]], owners_of: Any, node_id: str = ""
) -> dict[int, str]:
    """Run id by row id for the frames whose container has not been resolved.

    Resolved when read: first from the note made when the container was created
    (so a removed container still links), then, as a fallback, from the node's
    live listing. Called with no session open, because the listing asks the
    node. An answer is kept on the row, in a scope of its own; one that could
    not be found stays empty and is asked again. A *failed* listing is not an
    answer: only a successful one says a container is unclaimed.
    """
    now = _now()
    pending = [f for f in frames if f["container_id"] and not f["run_id"]]
    if not pending:
        return {}
    known = runs_of(f["container_id"] for f in pending)
    found = {
        f["id"]: known[f["container_id"][:12]]
        for f in pending
        if known.get(f["container_id"][:12])
    }
    with _attr_lock:
        unclaimed = dict(_negative)
    rest = [
        f
        for f in pending
        if f["id"] not in found
        and unclaimed.get((node_id, f["container_id"][:12]), 0.0) <= now
    ]
    if rest and owners_of is not None:
        owners = _ask_owners(owners_of, node_id, now)
        if owners is not None:
            for f in rest:
                cid = f["container_id"][:12]
                if owners.get(cid):
                    found[f["id"]] = owners[cid]
                else:
                    _remember_unclaimed(node_id, cid, now)
    if found:
        try:
            with session_scope() as db:
                for row_id, run_id in found.items():
                    row = db.get(NodeEventRow, row_id)
                    if row is not None:
                        row.run_id = run_id
        except Exception as exc:  # noqa: BLE001
            logger.debug("node events: could not keep attributions: %s", exc)
    return found


#: What an operator reads on the page for a kind whose id does not say it.
_SEARCH_WORDS = {
    "net.rdma_reg_mr_failed": "registration",
    GAP_KIND: "events missed restarted",
}


def _searchable(row: NodeEventRow) -> str:
    """A row as the page shows it, for :func:`history`'s ``q``."""
    frame = frame_of(row)
    detail = " ".join(f"{key}={value}" for key, value in frame["detail"].items())
    parts = (
        frame["timestamp"],
        row.kind,
        _SEARCH_WORDS.get(row.kind, ""),
        row.source,
        row.comm,
        str(row.pid or ""),
        row.container_id,
        row.run_id,
        detail,
    )
    return " ".join(part for part in parts if part).lower()


def _holds(text: str, words: list[str]) -> bool:
    return all(word in text for word in words)


def history(
    node_id: str,
    limit: int = DEFAULT_LIMIT,
    before_id: int | None = None,
    kind: str | None = None,
    owners_of: Any = None,
    q: str | None = None,
) -> dict[str, Any]:
    """One node's stored events, newest first, with how many are held.

    Paged by row id, which is the arrival order and has no ties: ``before_id``
    returns only rows with a smaller id, and ``next_before_id`` is the value to
    send for the next page (``None`` when this was the last). ``kind`` narrows
    to one kind; gap markers are always in an unfiltered read and left out of a
    filtered one. ``q`` keeps the rows holding every one of its words, over
    everything stored. ``total``, ``offset`` (how many are newer than this
    page) and ``oldest_id`` count what ``kind`` and ``q`` keep. ``owners_of``
    returns container id -> run id for the node and is called only when a row
    names a container that is not resolved yet.
    """
    capped = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    words = (q or "").lower().split()
    with session_scope() as db:
        kept = [NodeEventRow.node_id == node_id]
        if kind:
            kept.append(NodeEventRow.kind == kind)
        newest_first = (
            select(NodeEventRow).where(*kept).order_by(NodeEventRow.id.desc())
        )
        if words:
            # Read and matched here: retention holds a node to about a thousand
            # rows, and the detail is JSON that SQL would match by its quoting.
            matching = [
                row
                for row in db.execute(newest_first).scalars()
                if _holds(_searchable(row), words)
            ]
            total = len(matching)
            oldest = matching[-1].id if matching else None
            rows = [r for r in matching if before_id is None or r.id < before_id]
            offset = total - len(rows)
            rows = rows[: capped + 1]
        else:
            total, oldest = db.execute(
                select(func.count(), func.min(NodeEventRow.id)).where(*kept)
            ).one()
            offset = 0
            if before_id is not None:
                newest_first = newest_first.where(NodeEventRow.id < int(before_id))
                offset = db.execute(
                    select(func.count())
                    .select_from(NodeEventRow)
                    .where(*kept, NodeEventRow.id >= int(before_id))
                ).scalar_one()
            rows = db.execute(newest_first.limit(capped + 1)).scalars().all()
        more = len(rows) > capped
        rows = rows[:capped]
        frames = [frame_of(r) for r in rows]
        next_before = rows[-1].id if more and rows else None
    # The read is finished and its session closed: asking the node (which can
    # take seconds) must not hold a connection.
    try:
        resolved = _attribute(frames, owners_of, node_id)
    except Exception as exc:  # noqa: BLE001 — a label never fails the read
        logger.debug("node events: attribution failed: %s", exc)
        resolved = {}
    for frame in frames:
        frame["run_id"] = frame["run_id"] or resolved.get(frame["id"], "")
    return {
        "node_id": node_id,
        "events": frames,
        "total": int(total),
        "offset": int(offset),
        #: The oldest id still held: a reader keeping a list drops what
        #: is older, because retention removed it.
        "oldest_id": int(oldest) if oldest is not None else None,
        "limit": capped,
        "next_before_id": next_before,
    }


# ── The poller ───────────────────────────────────────────────────────────────


class EventSampler:
    """One thread polling every registered node's event ring on a timer.

    A leader loop: ``app._register_leader_loops`` starts and stops it with the
    lease, so only the leader polls."""

    def __init__(self, interval: float = POLL_INTERVAL_SECONDS) -> None:
        self._interval = interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._pool_size = 0
        self._inflight: set[str] = set()
        self._backoff: dict[str, float] = {}
        #: node id -> ``None`` (answered) or ``(reason, detail)``.
        self._status: dict[str, tuple[str, str] | None] = {}
        #: node id -> what its last answer said about each source (#317).
        self._sources: dict[str, list[dict[str, Any]]] = {}
        #: node id -> the ``boot_epoch`` of the answer ``_sources`` came from.
        self._sources_epoch: dict[str, int] = {}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="node-events", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        with self._lock:
            pool, self._pool = self._pool, None
            self._pool_size = 0
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            began = time.monotonic()
            try:
                self.poll_once()
                leadership.loop_pass("node-events")
            except Exception as exc:  # noqa: BLE001 — one bad sweep is not the last
                leadership.loop_failed("node-events", exc)
                warn_once(
                    logger,
                    ("sweep", "node-events"),
                    "Node events sweep failed: %s",
                    exc,
                )
            self._stop.wait(max(0.0, self._interval - (time.monotonic() - began)))

    def poll_once(self, services: Any | None = None) -> None:
        """Ask every registered node at once; forget the ones that are gone."""
        if self._stop.is_set():
            return
        # The generation is read before the registry: a node removed after this
        # point stays forgotten even though this listing still holds it.
        with _write_lock:
            generation = _forget_generation
        records = tools.node_stats._registry_nodes()
        resolve = tools.node_stats._services(services)
        keep: set[str] = set()
        started: list[Any] = []
        now = _now()
        pool = self._pool_for(len(records))
        for record in records:
            try:
                node_id = str(getattr(record, "id", "") or "")
                if not node_id:
                    continue
                keep.add(node_id)
                with _write_lock:
                    # Registered at a point after it was removed: a re-added
                    # node polls again.
                    if _forgotten.get(node_id, 0) <= generation:
                        _forgotten.pop(node_id, None)
                    elif node_id in _forgotten:
                        continue
                with self._lock:
                    if node_id in self._inflight or self._backoff.get(node_id, 0) > now:
                        continue
                # Resolved before the node is marked in flight: a record that
                # cannot be resolved must not leave the node excluded for ever.
                node = tools.node_stats._node_for(record)
                with self._lock:
                    if node_id in self._inflight:
                        continue
                    self._inflight.add(node_id)
                try:
                    started.append(pool.submit(self._ask, node_id, node, resolve))
                except Exception:
                    with self._lock:
                        self._inflight.discard(node_id)
                    raise
            except Exception as exc:  # noqa: BLE001 — one bad record, not the sweep
                logger.warning("node events: skipping a node record: %s", exc)
        wait(started, timeout=host_signals.CALL_TIMEOUT_SECONDS)
        with self._lock:
            inflight = set(self._inflight)
        with _write_lock:
            # A removed node's guard is only needed while a poll of it could
            # still be in flight; one absent from the registry and idle is done.
            for gone in [
                n for n in list(_forgotten) if n not in keep and n not in inflight
            ]:
                _forgotten.pop(gone, None)
        with self._lock:
            for gone in [k for k in self._status if k not in keep]:
                del self._status[gone]
            for gone in [k for k in self._backoff if k not in keep]:
                del self._backoff[gone]
            for gone in [k for k in self._sources if k not in keep]:
                del self._sources[gone]
                self._sources_epoch.pop(gone, None)

    def _pool_for(self, nodes: int) -> ThreadPoolExecutor:
        wanted = max(1, min(host_signals.MAX_PARALLEL_NODES, nodes))
        with self._lock:
            if self._pool is None or wanted > self._pool_size:
                if self._pool is not None:
                    self._pool.shutdown(wait=False)
                self._pool = ThreadPoolExecutor(
                    max_workers=wanted, thread_name_prefix="node-events"
                )
                self._pool_size = wanted
            return self._pool

    def _ask(self, node_id: str, node: Any, resolve: Any) -> None:
        try:
            self.poll_node(node_id, node, resolve)
        except Exception as exc:  # noqa: BLE001 — never lose the thread to one node
            logger.debug("node events: %s failed: %s", node_id, exc)
        finally:
            with self._lock:
                self._inflight.discard(node_id)

    def poll_node(self, node_id: str, node: Any, resolve: Any) -> int:
        """Read what the node's ring holds past the stored cursor and store it.

        Returns the rows written. A node that cannot be asked stores nothing
        and records why; the cursor is not touched.
        """
        total = 0
        for _ in range(MAX_PAGES):
            epoch, seq = cursor_of(node_id)
            try:
                service = resolve(node)
                answer = service.get_host_events(seq, PAGE, epoch)
            except Exception as exc:  # noqa: BLE001 — unknown is not empty
                self._set_status(node_id, _status_of(exc))
                # What the node said about its sources is not known now either.
                with self._lock:
                    self._sources.pop(node_id, None)
                    self._sources_epoch.pop(node_id, None)
                if agent_too_old(exc):
                    with self._lock:
                        self._backoff[node_id] = _now() + OLD_AGENT_BACKOFF_SECONDS
                return total
            sources = sources_of(answer)
            epoch_now = int(getattr(answer, "boot_epoch", 0) or 0)
            with self._lock:
                # A current agent names the sensor on every answer, so an
                # empty list after a real one is either the #317 build whose
                # concurrent poll answered with none (keep what it said: it
                # has not said anything changed) or an agent replaced by one
                # older than the field (believe it: nothing is known now). The
                # protocol carries no version, but a replacement is a restart,
                # and a restart is a new ``boot_epoch``: the guard holds only
                # within the epoch the last list came from.
                same_agent = self._sources_epoch.get(node_id) == epoch_now
                if sources or not (same_agent and self._sources.get(node_id)):
                    self._sources[node_id] = sources
                    self._sources_epoch[node_id] = epoch_now
            owners = _owners_for(service, answer)
            written = record(node_id, answer, owners)
            if written == FORGOTTEN:
                return total  # the node is gone: nothing to say about it
            if written < 0:
                # Answered, but the store would not take it: nothing moved, so
                # the same events are asked for again next time. Said out
                # loud: an empty list here would read as "nothing happened".
                self._set_status(node_id, (REASON_STORE_FAILED, STORE_FAILED_DETAIL))
                return total
            total += written
            self._set_status(node_id, None)
            with self._lock:
                self._backoff.pop(node_id, None)
            if len(answer.events) < PAGE:
                break
        return total

    def forget(self, node_id: str) -> None:
        """Drop what this sampler remembers about a node that was removed."""
        with self._lock:
            self._status.pop(node_id, None)
            self._backoff.pop(node_id, None)
            self._sources.pop(node_id, None)
            self._sources_epoch.pop(node_id, None)

    def _set_status(self, node_id: str, status: tuple[str, str] | None) -> None:
        with self._lock:
            self._status[node_id] = status

    def status(self, node_id: str) -> dict[str, Any]:
        """Whether the node's ring has been read, and why not when it has not,
        with what the last answer said about each source (``sources``)."""
        with self._lock:
            known = node_id in self._status
            status = self._status.get(node_id)
            sources = [dict(s) for s in self._sources.get(node_id, [])]
        if not known:
            return {
                "reachable": None,
                "reason": REASON_NO_POLL,
                "detail": None,
                "sources": [],
            }
        if status is None:
            return {
                "reachable": True,
                "reason": None,
                "detail": None,
                "sources": sources,
            }
        # A reason is a code the page words in the operator's language; the
        # only free text is what an unreachable node's error said.
        return {
            "reachable": status[0] != REASON_UNREACHABLE,
            "reason": status[0],
            "detail": (status[1] or None) if status[0] == REASON_UNREACHABLE else None,
            "sources": sources,
        }

    def source(self, node_id: str, name: str) -> dict[str, Any]:
        """``{available, reason}`` of one source on one node: ``available`` is
        ``None`` when nothing is known (never polled, unreachable, or an agent
        that does not say), so silence is never read as watching."""
        with self._lock:
            for entry in self._sources.get(node_id, []):
                if entry["source"] == name:
                    return {
                        "available": entry["available"],
                        "reason": entry["reason"],
                    }
        return {"available": None, "reason": None}


def sources_of(answer: Any) -> list[dict[str, Any]]:
    """What one ``HostEvents`` answer says about each source that can say:
    ``[{source, available, reason}]``. ``available`` is ``True`` (watching),
    ``False`` (not watching) or ``None`` (unknown: not asked yet, or still
    starting), and ``reason`` is ``None`` while watching. Empty from an agent
    older than the field."""
    from spark_pulse.agent import agent_pb2 as pb

    available_of = {
        pb.HostEventSource.WATCHING: True,
        pb.HostEventSource.NOT_WATCHING: False,
    }
    out = []
    for s in getattr(answer, "sources", ()):
        available = available_of.get(s.state)
        out.append(
            {
                "source": str(s.source),
                "available": available,
                "reason": None if available else (str(s.reason) or None),
            }
        )
    return out


STORE_FAILED_DETAIL = (
    "The node answered but its events could not be stored; they are asked "
    "for again on the next poll."
)


def _status_of(exc: BaseException) -> tuple[str, str]:
    text = str(exc)
    if agent_too_old(exc):
        return (
            REASON_AGENT_OLD,
            "This node's agent is too old to report host events; update it.",
        )
    return (REASON_UNREACHABLE, text[:200])


def live_owners(service: Any) -> dict[str, str]:
    """Container id (12 characters) -> run id from the node's managed
    containers. **Raises when the listing fails**: an empty dict is a listing
    that found nothing, which is a different thing from not knowing."""
    out: dict[str, str] = {}
    for container in service.list_managed_containers() or []:
        labels = getattr(container, "labels", {}) or {}
        run = str(labels.get(tools.node_stats.DEPLOYMENT_LABEL, ""))
        if run:
            out[str(getattr(container, "id", ""))[:12]] = run
    return out


def _owners_for(service: Any, answer: Any) -> dict[str, str]:
    """Container id -> run id at ingest, for events that name a container.

    The notes made at create first, then the live listing; a listing that
    fails gives nothing, and nothing is stored for what it could not say."""
    named = {e.event.container_id[:12] for e in answer.events if e.event.container_id}
    if not named:
        return {}
    found = runs_of(named)
    if named - set(found):
        try:
            for cid, run in live_owners(service).items():
                found.setdefault(cid, run)
        except Exception as exc:  # noqa: BLE001 — attribution is a nicety
            logger.debug("node events: could not attribute containers: %s", exc)
    return found


# ── Module singleton ─────────────────────────────────────────────────────────

_sampler: EventSampler | None = None
_sampler_lock = threading.Lock()


def get_sampler() -> EventSampler:
    global _sampler
    with _sampler_lock:
        if _sampler is None:
            _sampler = EventSampler()
        return _sampler


def start_sampler() -> EventSampler:
    sampler = get_sampler()
    sampler.start()
    return sampler


def stop_sampler() -> None:
    global _sampler
    with _sampler_lock:
        sampler, _sampler = _sampler, None
    if sampler is not None:
        sampler.stop()


def snapshot(
    node_id: str,
    limit: int = DEFAULT_LIMIT,
    before_id: int | None = None,
    kind: str | None = None,
    node: Any = None,
    q: str | None = None,
) -> dict[str, Any]:
    """What the API says about one node: its stored events and whether it can
    be asked right now. ``node`` (its registry record) lets the read resolve
    which run a container belonged to."""

    def owners_of() -> dict[str, str]:
        service = tools.node_stats._services()(tools.node_stats._node_for(node))
        return live_owners(service)

    status = get_sampler().status(node_id)
    # A node known to be unreachable is not asked anything for the sake of a
    # label: its stored events read as they are.
    ask = node is not None and status["reason"] != REASON_UNREACHABLE
    answer = history(node_id, limit, before_id, kind, owners_of if ask else None, q)
    answer.update(status)
    return answer
