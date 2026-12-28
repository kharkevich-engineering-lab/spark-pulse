"""The health sweep: the doctor's light checks on every node, kept (#271).

The doctor runs when somebody opens a node. What matters develops between
visits: an Xid after a thermal event, a link that fell to 25 Gb, a clock that
drifted, a swap that started to move. This module asks every node, on an
interval, the light tier of the doctor's catalogue and keeps the answer where
the node page and the Nodes list read it.

**One typed read per node per sweep.** Each node is asked with a single
``Diagnose`` at ``tier: light`` through its own agent — the control node over
its own agent, as any peer — naming only the light checks. Never SSH, never a
repair, never the doctor's full path. A node still answering the previous
sweep's question is not asked again, and one that a run is starting on is left
alone: the sweep must never be able to cause the outage it reports.

**Unknown is not ok.** A node that cannot be asked keeps its last result and is
marked ``stale`` with the reason; it never turns green. A read the agent could
not take is an ``unknown`` finding, as in the doctor.

**Deltas.** A finding that took numeric readings (the swap counters, the fabric
error counters) hands them back as :attr:`Finding.readings`; they are stored
beside the findings and given to that check at the next sweep as
``CheckContext.previous``, which is what lets those checks say "climbing" or
"swapping" rather than "no baseline yet". A node that could not be read keeps
its last readings, so one missed sweep does not forget a baseline.

**Leader-only.** The loop is registered with :mod:`leadership` by ``app.py``;
only the lease holder runs it. The interval is ``doctor.sweep_interval_seconds``
(0 is off), read on every tick so a change in Settings applies without a
restart, and the first sweep starts after a random delay so a control plane
that restarts with its nodes does not ask them all in the same second.

Real-only: a table and a sampler that reaches every node through the switch,
so it is the same code in both modes.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable

from sqlalchemy import JSON, Boolean, Float, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.tools import leadership
from spark_pulse import tools
from spark_pulse.db import Base, session_scope
from spark_pulse.tools import run_state

logger = logging.getLogger(__name__)

#: How long one sweep waits for a node before leaving it stale. The agent's own
#: budget for a light read is far inside this; the hub's wait is not, so the
#: sweep stops waiting rather than the hub.
NODE_DEADLINE_SECONDS = 20.0

#: The first sweep starts this long after the sampler does, plus up to
#: ``JITTER_MAX_SECONDS`` of chance.
JITTER_MIN_SECONDS = 5.0
JITTER_MAX_SECONDS = 30.0

#: The loop wakes this often to see whether a sweep is due; the interval itself
#: is read from the settings at each wake.
TICK_SECONDS = 1.0

__all__ = [
    "NODE_DEADLINE_SECONDS",
    "NodeHealthRow",
    "HealthSweeper",
    "forget",
    "health_of",
    "start_sampler",
    "stop_sampler",
    "sweep_once",
]


class NodeHealthRow(Base):
    """The latest sweep result of one node, and the readings the next one needs."""

    __tablename__ = "node_health"

    node_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: The findings as dicts, without their ``readings``.
    findings: Mapped[list] = mapped_column(JSON, default=list)
    #: ``{check id: {reading: number}}`` for the delta checks.
    readings: Mapped[dict] = mapped_column(JSON, default=dict)
    #: When the node last answered; ``None`` for a node that never has.
    checked_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: When ``readings`` were taken: a baseline older than a few intervals is
    #: not handed to a check, because a delta over a long gap says nothing.
    readings_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    stale: Mapped[bool] = mapped_column(Boolean, default=False)
    stale_reason: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


# ── What a read of the table says ────────────────────────────────────────────


#: What a stored row says while the sweep is switched off. Computed on read, so
#: turning the sweep back on clears it at the next sweep with nothing to undo.
SWEEP_OFF_REASON = "the health sweep is off"


def _sweep_off() -> bool:
    return _interval() <= 0


def health_of(node_id: str) -> dict[str, Any]:
    """What the sweep last found on a node, in the shape the route returns.

    A node never swept has no findings and no ``checked_at``; the page says so
    rather than calling it healthy.
    """
    with session_scope() as db:
        row = db.get(NodeHealthRow, node_id)
        if row is None:
            return {
                "node_id": node_id,
                "findings": [],
                "checked_at": None,
                "stale": False,
                "reason": "",
                "swept": False,
                "off": _sweep_off(),
            }
        off = _sweep_off()
        return {
            "node_id": node_id,
            "findings": [dict(f) for f in (row.findings or [])],
            "checked_at": row.checked_at,
            "stale": bool(row.stale) or off,
            "reason": SWEEP_OFF_REASON if off else (row.stale_reason or ""),
            "swept": True,
            "off": off,
        }


def all_health() -> dict[str, dict[str, Any]]:
    """Every node's row, keyed by node id, for the Nodes list."""
    with session_scope() as db:
        rows = db.execute(select(NodeHealthRow)).scalars().all()
        off = _sweep_off()
        return {
            r.node_id: {
                "findings": [dict(f) for f in (r.findings or [])],
                "stale": bool(r.stale) or off,
                "checked_at": r.checked_at,
            }
            for r in rows
        }


def _one_row(node_id: str) -> dict[str, Any] | None:
    """One node's row in the shape :func:`all_health` gives, or ``None``."""
    with session_scope() as db:
        r = db.get(NodeHealthRow, node_id)
        if r is None:
            return None
        return {
            "findings": [dict(f) for f in (r.findings or [])],
            "stale": bool(r.stale) or _sweep_off(),
            "checked_at": r.checked_at,
        }


def worst_status(node_id: str, rows: dict[str, dict[str, Any]] | None = None) -> str:
    """``broken``, ``warn``, ``unknown`` or ``ok`` for the Nodes list; ``""`` when
    the node has never been swept. The list draws a dot for ``warn`` and
    ``broken`` only. A ``broken`` light finding is a ``warn`` for the
    node, never offline, so the list asks this and maps it."""
    # One node asks for its own row, not the whole table.
    row = rows.get(node_id) if rows is not None else _one_row(node_id)
    if row is None:
        return ""
    statuses = {f.get("status") for f in row["findings"]}
    if "broken" in statuses:
        return "broken"
    if "warn" in statuses or row["stale"]:
        return "warn"
    # Unknown is neither a warning nor a pass: a node whose reads all came back
    # unknown has not been shown to be fine.
    if statuses and statuses <= {"unknown"}:
        return "unknown"
    return "ok"


def forget(node_id: str) -> None:
    """Drop a removed node's row."""
    try:
        with session_scope() as db:
            row = db.get(NodeHealthRow, node_id)
            if row is not None:
                db.delete(row)
    except Exception:  # noqa: BLE001 — a row left behind is pruned at the next sweep
        logger.debug("could not forget the health of %s", node_id, exc_info=True)


# ── One sweep ────────────────────────────────────────────────────────────────


#: Figures that move on their own: throughput, sizes and durations. A number
#: that says *which* thing is wrong is kept: every code in an ``Xid ...`` list,
#: a kernel release, a count of failed items, a drive's name.
_MOVING = re.compile(
    r"\d+(?:[.,:]\d+)*(?=\s*(?:pages?|[KMGT]i?B|[KMGT]B|bytes?|MiB|GiB|kB|s\b|ms\b|"
    r"seconds?|out|tok/s|MB/s|GB/s|Gb/s|%|C\b|W\b))"
)
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?: UTC)?")


def _stable(detail: str) -> str:
    """A sentence without the figures that move on their own, so a delta check's
    throughput does not publish a frame every sweep while a new Xid code, a
    different drive or one more failed item still does."""
    return _MOVING.sub("#", _STAMP.sub("#", detail or ""))


def _signature(findings: list[dict[str, Any]], stale: bool) -> tuple:
    """What a viewer would see change: which check says what, with its verdict,
    remedy and the sentence's wording, not the time, the raw readings or the
    figures in it. A changed Xid set or a different drive still changes the
    signature (the sentence names them); swap noise does not."""
    return (
        stale,
        tuple(
            sorted(
                (
                    f["check"],
                    f["status"],
                    f.get("verdict", ""),
                    f.get("remedy", ""),
                    # A finding's own typed marker is the structured part
                    # (an offered fix, a persistence mode): no wording needed.
                    f.get("reading", ""),
                    _stable(f.get("detail", "")),
                )
                for f in findings
            )
        ),
    )


#: A run counts as starting only while it has moved this recently: one stuck
#: ``pulling`` for hours must not switch a node's health off for good.
STARTING_FRESH_SECONDS = 1800.0


def _recent(record: dict[str, Any], now: float) -> bool:
    """Whether a starting run has a start or creation time inside the window.
    A record whose times cannot be read is not recent: taking it as recent would
    hold its nodes back for as long as the record lasts."""
    from datetime import datetime

    for key in ("started_at", "created_at"):
        text = str(record.get(key) or "")
        if not text:
            continue
        try:
            moment = datetime.fromisoformat(text).timestamp()
        except ValueError:
            continue
        return now - moment <= STARTING_FRESH_SECONDS
    return False


def _starting_keys(now: float | None = None) -> set[str]:
    """The nodes (by :func:`placement._node_key`) a run is starting on: status
    ``starting`` or ``pulling`` and started recently. A run queued or pending
    for hours does not hold a node back."""
    from spark_pulse.tools import placement

    now = time.time() if now is None else now
    held: set[str] = set()
    for record in placement._load_records():
        if not run_state.is_in_flight(record):
            continue
        if not _recent(record, now):
            continue
        held |= placement._occupied_nodes(record) or set()
    return held


def _node_key_of(record: Any) -> str:
    from spark_pulse.tools import placement

    if getattr(record, "is_control_plane", False):
        return ""
    address = str(getattr(record, "address", "") or "").strip()
    if not address:
        # A peer with no address is not the control node, whatever an empty
        # key would say: it can match no run, so it is keyed by its own id.
        return f"node:{getattr(record, 'id', '')}"
    return placement._node_key(address)


class _Before:
    """What the table held for a node before this sweep wrote to it."""

    def __init__(
        self,
        findings: list[dict[str, Any]],
        readings: dict[str, Any],
        readings_at: float | None,
        stale: bool,
        existed: bool,
    ) -> None:
        self.findings, self.readings, self.readings_at = findings, readings, readings_at
        self.stale, self.existed = stale, existed

    def signature(self) -> tuple | None:
        return _signature(self.findings, self.stale) if self.existed else None


def _stored(node_id: str) -> _Before:
    with session_scope() as db:
        row = db.get(NodeHealthRow, node_id)
        if row is None:
            return _Before([], {}, None, False, False)
        return _Before(
            list(row.findings or []),
            dict(row.readings or {}),
            row.readings_at,
            bool(row.stale),
            True,
        )


def _write(
    node_id: str,
    *,
    findings: list[dict[str, Any]] | None,
    readings: dict[str, Any] | None,
    checked_at: float | None,
    stale: bool,
    reason: str,
    now: float,
    readings_at: float | None = None,
) -> None:
    """Store one node's result. ``findings=None`` keeps what was there: the
    node could not be asked, and its last answer stands, marked stale."""
    with session_scope() as db:
        row = db.get(NodeHealthRow, node_id)
        if row is None:
            db.add(
                NodeHealthRow(
                    node_id=node_id,
                    findings=findings or [],
                    readings=readings or {},
                    checked_at=checked_at,
                    readings_at=readings_at,
                    stale=stale,
                    stale_reason=reason,
                    updated_at=now,
                )
            )
            return
        if findings is not None:
            row.findings = findings
            row.readings = readings or {}
            row.checked_at = checked_at
            row.readings_at = readings_at
        row.stale = stale
        row.stale_reason = reason
        row.updated_at = now


class _Unasked(Exception):
    """A node the sweep could not get an answer from."""


def _context_of(record: Any) -> Any:
    from spark_pulse.agent.doctor_checks import CheckContext
    from spark_pulse.agent import doctor

    node_id = record.id
    facts = tools.node_facts.facts_for(node_id)
    try:
        fabric = doctor.fabric_record_for(
            node_id, control_node=bool(getattr(record, "is_control_plane", False))
        )
        fabric_error = ""
    except Exception as exc:  # noqa: BLE001 — a registry fault leaves fabric unjudged
        fabric, fabric_error = None, str(exc)[:160]
    return (
        CheckContext(
            runtime=str(getattr(facts, "container_runtime", "") or ""),
            control_node=bool(getattr(record, "is_control_plane", False)),
            facts=facts,
            fabric=fabric,
            system="darwin" if tools.node_facts.is_mac(node_id) else "linux",
        ),
        fabric_error,
    )


def _ask(record: Any, resolve: Callable[[Any], Any]) -> tuple[Any, Any, Any, dict]:
    """The blocking part: build the one request, send it, read the typed answer.

    Returns ``(checks, request, base context, reads)``. Raises :class:`_Unasked`
    for a node that gave no answer at all.
    """
    from spark_pulse.agent import diagnosis, doctor

    base, fabric_error = _context_of(record)
    checks = [
        c
        for c in doctor.light_checks(base)
        if not (fabric_error and c.category == "fabric")
    ]
    request = doctor.light_request(checks)
    if not request.checks:
        # Nothing to ask for (every light check is off for this node): an empty
        # answer to an empty question is not a node that failed to answer.
        return checks, request, base, {}
    service = resolve(tools.node_stats._node_for(record))
    request.sent_at = time.time()
    try:
        message = service.diagnose(request.to_pb())
    except Exception as exc:  # noqa: BLE001 — every transport failure alike
        reason, outdated = diagnosis.words_of(exc)
        if outdated:
            raise _Unasked(
                "the node's agent is too old to take this read: update the agent"
            ) from exc
        raise _Unasked(f"the node's agent could not run the checks: {reason}") from exc
    request.received_at = time.time()
    if not message.findings:
        raise _Unasked("the node's agent answered none of the reads")
    return checks, request, base, diagnosis.reads_of(message, request.checks)


def sweep_once(
    services: Callable[[Any], Any] | None = None,
    *,
    clock: Callable[[], float] = time.time,
    deadline: float = NODE_DEADLINE_SECONDS,
    inflight: set[str] | None = None,
    pool: ThreadPoolExecutor | None = None,
    interval: int | None = None,
) -> dict[str, str]:
    """Ask every node once and keep the answers; return ``{node id: outcome}``.

    Outcomes: ``ok`` (answered), ``stale`` (could not be asked, last result
    kept), ``skipped:starting`` (a run is starting there), ``skipped:inflight``
    (the previous question is still out), ``skipped:dead``. One probe per node;
    nothing else is sent.
    """
    from spark_pulse.agent import doctor
    from spark_pulse.agent.doctor_checks import FLEET_CHECKS, evaluate_fleet

    every = interval if interval is not None else _interval()
    resolve = tools.node_stats._services(services)
    inflight = inflight if inflight is not None else set()
    outcomes: dict[str, str] = {}
    now = clock()
    records = [r for r in tools.node_stats._registry_nodes() if _sweepable(r)]
    known = {r.id for r in records}
    try:
        with session_scope() as db:
            for row in db.execute(select(NodeHealthRow)).scalars().all():
                if row.node_id not in known:
                    db.delete(row)
    except Exception:  # noqa: BLE001 — pruning is housekeeping
        logger.debug("could not prune node health", exc_info=True)

    starting = _starting_keys(now)
    asked: list[Any] = []
    for record in records:
        if getattr(record, "state", "") == "dead":
            _mark_stale(
                record.id, "the node is marked dead", now, outcomes, "skipped:dead"
            )
        elif _node_key_of(record) in starting:
            outcomes[record.id] = "skipped:starting"
        elif record.id in inflight:
            outcomes[record.id] = "skipped:inflight"
        else:
            asked.append(record)
    if not asked:
        return outcomes

    own_pool = pool is None
    pool = pool or ThreadPoolExecutor(
        max_workers=min(8, len(asked)), thread_name_prefix="node-health"
    )
    futures: dict[Any, Any] = {}
    for record in asked:
        inflight.add(record.id)
        future = pool.submit(_ask, record, resolve)
        future.add_done_callback(lambda _f, node=record.id: inflight.discard(node))
        futures[future] = record
    done, not_done = wait(futures, timeout=deadline)

    answered: dict[str, tuple[Any, ...]] = {}
    for future in done:
        record = futures[future]
        try:
            answered[record.id] = future.result()
        except _Unasked as exc:
            _mark_stale(record.id, str(exc), now, outcomes)
        except Exception as exc:  # noqa: BLE001 — one node's fault is its own
            logger.debug("health sweep of %s failed", record.id, exc_info=True)
            _mark_stale(record.id, f"the sweep failed: {exc}"[:200], now, outcomes)
    for future in not_done:
        record = futures[future]
        _mark_stale(
            record.id,
            f"no answer within {int(deadline)}s",
            now,
            outcomes,
        )
    if own_pool:
        pool.shutdown(wait=False, cancel_futures=True)

    fleet = evaluate_fleet(
        {node: parts[3] for node, parts in answered.items()}, FLEET_CHECKS
    )
    for node_id, (checks, request, base, reads) in answered.items():
        before = _stored(node_id)
        # A baseline from long ago is no baseline: three intervals at most.
        fresh = (
            before.readings_at is not None
            and every > 0
            and now - before.readings_at <= 3 * every
        )
        old_readings = dict(before.readings) if fresh else {}
        # A swap rate over a gap of several sweeps turns an old burst into
        # "swapping now": its baseline may be at most a sweep and a half old.
        if before.readings_at is None or now - before.readings_at > 1.5 * every:
            old_readings.pop("swap", None)
        found = doctor.judge_light(
            checks,
            reads,
            base,
            request,
            previous=old_readings,
            previous_age=(
                now - before.readings_at if before.readings_at is not None else None
            ),
        )
        for item in fleet:
            if node_id in item.node_ids:
                found.append(item.finding)
        readings: dict[str, Any] = dict(old_readings)
        rows: list[dict[str, Any]] = []
        for finding in found:
            data = dataclasses.asdict(finding)
            took = data.pop("readings", None)
            if took:
                readings[finding.check] = took
            rows.append(data)
        _write(
            node_id,
            findings=rows,
            readings=readings,
            checked_at=now,
            stale=False,
            reason="",
            now=now,
            readings_at=now,
        )
        outcomes[node_id] = "ok"
        if before.existed:
            tools.doctor_history.record_changes(node_id, before.findings, rows)
        if before.signature() != _signature(rows, False):
            _publish(node_id, rows, stale=False)
    return outcomes


def _mark_stale(
    node_id: str,
    reason: str,
    now: float,
    outcomes: dict[str, str],
    outcome: str = "stale",
) -> None:
    """Keep the last result, mark it stale, and say so if that is news."""
    before = _stored(node_id)
    _write(
        node_id,
        findings=None,
        readings=None,
        checked_at=None,
        stale=True,
        reason=reason,
        now=now,
    )
    outcomes[node_id] = outcome
    if not (before.existed and before.stale):
        _publish(node_id, before.findings, stale=True)


def _sweepable(record: Any) -> bool:
    """A node that is admitted, real and not waiting at the door.

    One awaiting approval, pending or denied has nothing to ask and gets no
    health at all, rather than a stale row that reads as a fault. A registered
    node the ledger has no entry for is still asked: it may simply have no
    agent yet, which is stale with its reason.
    """
    from spark_pulse.agent import runtime as agent_runtime

    if tools.node_registry.is_inert_control(record):
        return False
    if getattr(record, "state", "") == "awaiting_approval":
        return False
    current = agent_runtime.current()
    if current is None:
        return True
    agent_id = (
        current.control_node_id
        if getattr(record, "is_control_plane", False)
        else record.id
    )
    entry = current.server.ledger.get(agent_id) if agent_id else None
    return entry is None or getattr(entry, "state", "") == "accepted"


def _publish(node_id: str, findings: list[dict[str, Any]], *, stale: bool) -> None:
    """One ``node_health`` frame on the shared broadcaster, for a change only.

    Never raises: a frame nobody reads must not fail a sweep.
    """
    try:
        from spark_pulse.sse import _get_event_broadcaster
        from spark_pulse.tools.backends.docker import state
        from spark_pulse.tools.events import DeploymentEvent, EventType

        worst = (
            "broken"
            if any(f.get("status") == "broken" for f in findings)
            else (
                "warn"
                if stale or any(f.get("status") == "warn" for f in findings)
                else "ok"
            )
        )
        event = DeploymentEvent(
            event_type=EventType.NODE_HEALTH,
            resource=node_id,
            resource_type="node",
            message=worst,
            metadata={"stale": stale, "status": worst, "findings": len(findings)},
        )
        broadcaster = _get_event_broadcaster()
        loop = state._loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(broadcaster.emit(event), loop)
    except Exception:  # noqa: BLE001
        logger.debug("could not publish the health of %s", node_id, exc_info=True)


# ── The loop ─────────────────────────────────────────────────────────────────


def _interval() -> int:
    from spark_pulse.config import config

    return config.doctor_sweep_interval_seconds


class HealthSweeper:
    """A thread that runs :func:`sweep_once` when the interval says it is due.

    ``clock``, ``interval`` and ``jitter`` are injected so a test can drive the
    schedule: :meth:`tick` is the whole decision, and the thread only calls it.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        interval: Callable[[], int] = _interval,
        jitter: Callable[[], float] | None = None,
        sweep: Callable[[], Any] | None = None,
    ) -> None:
        self._clock = clock
        self._interval = interval
        self._jitter = jitter or (
            lambda: random.uniform(JITTER_MIN_SECONDS, JITTER_MAX_SECONDS)
        )
        self._sweep = sweep or self._default_sweep
        self._inflight: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._due: float | None = None
        #: When the last sweep began, so a shorter interval counts from it.
        self._last: float | None = None
        self.sweeps = 0

    def _default_sweep(self) -> Any:
        return sweep_once(inflight=self._inflight)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._due = self._clock() + self._jitter()
        self._thread = threading.Thread(
            target=self._loop, name="node-health", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)

    def tick(self) -> bool:
        """Sweep if one is due; return whether it ran. With the interval at 0
        nothing runs, and turning it back on starts a fresh jittered wait."""
        every = self._interval()
        if every <= 0:
            self._due = None
            return False
        now = self._clock()
        if self._due is None:
            self._due = now + self._jitter()
            return False
        # A shorter interval applies from the next tick, not after the old wait.
        if self._last is not None:
            self._due = min(self._due, self._last + every)
        if now < self._due:
            return False
        self._due = now + every
        self._last = now
        try:
            self._sweep()
        except Exception:  # noqa: BLE001 — one bad sweep is not the last
            logger.exception("node health sweep failed")
        self.sweeps += 1
        return True

    def _loop(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            self.tick()
            leadership.loop_pass("node-health")


_sweeper: HealthSweeper | None = None
_sweeper_lock = threading.Lock()


def start_sampler() -> HealthSweeper:
    global _sweeper
    with _sweeper_lock:
        if _sweeper is None:
            _sweeper = HealthSweeper()
        sweeper = _sweeper
    sweeper.start()
    return sweeper


def stop_sampler() -> None:
    global _sweeper
    with _sweeper_lock:
        sweeper, _sweeper = _sweeper, None
    if sweeper is not None:
        sweeper.stop()
