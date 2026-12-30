"""Host pressure signals: PSI and the reclaim counters, as a series.

Most of what a memory incident needs is a plain ``/proc`` read that needs no
privilege: ``/proc/pressure/memory`` (PSI) says how much of the time tasks
were stalled on memory, and a handful of ``/proc/vmstat`` counters
(``allocstall_*``, ``compact_stall``, ``oom_kill``, ``pgmajfault``,
``pswpin``/``pswpout``) say that the node was reclaiming and compacting. This
module samples them from every node, through its agent, every five seconds.

It is the pattern of :mod:`engine_metrics`: a bounded in-memory ring per node
(``RING_SIZE`` readings, an hour) and a sampler started by ``lifespan``. Every
reading also goes to :mod:`metric_history`, which keeps the days before that hour
and what a restart takes from the ring.

**The idle cost is one ``/proc`` read per node per tick and no process.** The
request carries ``include: ["proc_pressure"]`` and the agent then reads two
files and never forks ``nvidia-smi``, which is 25 ms on a good day and eight
seconds with a wedged driver.

**A counter that goes backwards is a restart, not a rate.** vmstat counters
are cumulative since boot, so a reboot starts them again at zero. The rate for
that interval is ``None`` and the reading says ``counter_reset``; the chart
breaks its line there rather than drawing a negative or a spike.

**A node that cannot be asked contributes no sample, never a zero.** Its
availability becomes ``unreachable`` and the ring keeps what it had.

**Stalls ride the same call (#256).** The request also names ``stalls``: the
agent then asks the helper's eBPF probe for the last minute of direct-reclaim
and compaction stalls, aggregated in the kernel, and the reading carries them as
``reclaim_stall_ms_per_min`` and ``compaction_stall_ms_per_min``. A node whose
probe is not attached (no helper, no BTF, no capability) has ``None`` there and
says why in ``snapshot()["stalls"]``; a node whose probe is attached and saw
nothing has a real ``0.0``, because the probe was looking.

Real-only, like :mod:`footprints`: a thread reaching every node through the
agent switch is the same code in both modes.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

from spark_pulse.tools import leadership, metric_history
from spark_pulse.logging_setup import warn_once
from spark_pulse import tools
from spark_pulse.config import config

logger = logging.getLogger(__name__)


def _now() -> float:
    """The clock, as a module hook so a test moves it without touching ``time``."""
    return time.time()


#: Seconds between samples of every node.
SAMPLE_INTERVAL_SECONDS = 5.0

#: Readings kept per node: an hour at the interval above.
RING_SIZE = 720

#: The one section of ``GetNodeStats`` this sampler asks for. Asserted by the
#: tests, because it is what keeps the agent from starting ``nvidia-smi``.
INCLUDE = ("proc_pressure", "stalls", "memory_guard")

REASON_UNREACHABLE = "unreachable"
REASON_NO_PSI = "no_psi"
REASON_NO_SAMPLE = "no_sample"
REASON_AGENT_OLD = "agent_old"
REASON_NO_DATA = "no_data"
#: An agent that did not say why it has no stall summaries (an older one).
STALLS_UNKNOWN = "this node's agent did not report stall summaries"
SLOW_DETAIL = "slow to answer"

#: Nodes asked at once, and how long one answer may take before the sweep
#: moves on. A slow node never delays the others; its own late answer is still
#: recorded when it arrives, against its own clock.
MAX_PARALLEL_NODES = 32
CALL_TIMEOUT_SECONDS = 3.0

#: An agent that ignores the field mask is asked once a minute, not every tick.
OLD_AGENT_BACKOFF_SECONDS = 60.0

#: A silence longer than this many sample intervals is a gap, not a slow tick.
GAP_FACTOR = 3

REASON_DETAIL: dict[str, str] = {
    REASON_UNREACHABLE: (
        "The node's agent did not answer, so nothing is being sampled from it."
    ),
    REASON_NO_PSI: (
        "This node's kernel publishes no /proc/pressure/memory, most likely "
        "because it was booted with psi=0. The reclaim counters are still read."
    ),
    REASON_NO_SAMPLE: "No sample has been taken from this node yet.",
    REASON_NO_DATA: (
        "The node's agent could read neither /proc/pressure/memory nor " "/proc/vmstat."
    ),
    REASON_AGENT_OLD: (
        "This node's agent is too old to honour the stats mask; update it. "
        "Pressure is not sampled from it until it answers correctly."
    ),
}

#: Counter name -> reading field, for the plain (single counter) rates.
_PER_MINUTE = {
    "compact_stall": "compact_stalls_per_minute",
    "compact_fail": "compact_fails_per_minute",
    "oom_kill": "oom_kills_per_minute",
}
_PER_SECOND = {
    "pgmajfault": "major_faults_per_second",
    "pswpin": "swap_in_per_second",
    "pswpout": "swap_out_per_second",
}
ALLOCSTALL_PREFIX = "allocstall_"


@dataclass(frozen=True)
class Reading:
    """One instant on one node, plus the rates since the previous instant.

    ``None`` is "the node did not say" or "no rate is knowable here", and is
    never filled in.
    """

    t: float
    psi_some_avg10: float | None = None
    psi_some_avg60: float | None = None
    psi_full_avg10: float | None = None
    psi_full_avg60: float | None = None
    #: Direct-reclaim stalls (the sum of every ``allocstall_*``) per minute.
    reclaim_stalls_per_minute: float | None = None
    compact_stalls_per_minute: float | None = None
    compact_fails_per_minute: float | None = None
    oom_kills_per_minute: float | None = None
    major_faults_per_second: float | None = None
    swap_in_per_second: float | None = None
    swap_out_per_second: float | None = None
    oom_kills_total: float | None = None
    #: Milliseconds the node's tasks spent in direct reclaim and in compaction
    #: over the last minute, from the helper's probe (#256). ``None``: the probe
    #: is not attached on this node (``snapshot()["stalls"]`` says why), which is
    #: not the same as ``0.0``.
    reclaim_stall_ms_per_min: float | None = None
    compaction_stall_ms_per_min: float | None = None
    #: A counter went backwards since the previous reading: the node rebooted.
    counter_reset: bool = False
    #: More than ``GAP_FACTOR`` intervals passed since the previous reading, so
    #: no rate is claimed across it; the chart breaks the line here.
    gap: bool = False
    #: The raw cumulative counters this reading was differenced from.
    counters: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("counters", None)
        return data


def _allocstall_total(counters: dict[str, int]) -> int | None:
    values = [v for k, v in counters.items() if k.startswith(ALLOCSTALL_PREFIX)]
    return sum(values) if values else None


def _rate(
    previous: float | None,
    current: float | None,
    dt: float,
    scale: float,
) -> tuple[float | None, bool]:
    """``(rate, reset)`` for one counter across one interval.

    A counter that went backwards is a reboot: no rate, and the reset is
    reported. It never returns a negative rate.
    """
    if previous is None or current is None:
        return None, False
    if current < previous:
        return None, True
    if dt <= 0:
        return None, False
    return (current - previous) / dt * scale, False


def stall_rates(stats: Any) -> tuple[float | None, float | None]:
    """``(reclaim, compaction)`` stall milliseconds per minute from a
    ``NodeStats``, or ``(None, None)`` when the helper's probe did not answer.

    The helper reports a window (``stalls_window_seconds``) only when its probe
    is attached, so an idle node's empty list with a window is a real zero and
    a missing window is unknown.
    """
    window = int(getattr(stats, "stalls_window_seconds", 0) or 0)
    if window <= 0:
        return None, None
    totals = {"reclaim": 0, "compaction": 0}
    for summary in stats.stalls:
        if summary.kind in totals:
            totals[summary.kind] += int(summary.total_ns)
    scale = 60.0 / window / 1e6
    # Reclaim answered; compaction that is not measured is unknown, not zero.
    compaction = (
        None if stall_note(stats, "compaction") else totals["compaction"] * scale
    )
    return totals["reclaim"] * scale, compaction


def stall_note(stats: Any, which: str) -> str | None:
    """What the agent said about part of the stalls: ``stalls: <which>: <text>``
    (``compaction`` is not measured, ``degraded`` is the probe struggling)."""
    prefix = f"stalls: {which}:"
    for line in stats.unavailable:
        if line.startswith(prefix):
            return line[len(prefix) :].strip() or STALLS_UNKNOWN
    return None


def stalls_unavailable(stats: Any) -> str | None:
    """Why the node has no stall summaries (the agent's ``stalls: <reason>``
    line), or ``None`` when it answered."""
    if int(getattr(stats, "stalls_window_seconds", 0) or 0) > 0:
        return None
    for line in stats.unavailable:
        if line.startswith("stalls:"):
            return line[len("stalls:") :].strip() or STALLS_UNKNOWN
    return STALLS_UNKNOWN


def reading_from(
    t: float,
    counters: dict[str, int],
    pressure: Any | None,
    previous: Reading | None,
    max_gap: float | None = None,
    stalls: tuple[float | None, float | None] = (None, None),
) -> Reading:
    """Build a reading from one node answer and the reading before it."""
    fields: dict[str, Any] = {
        "t": t,
        "counters": dict(counters),
        "reclaim_stall_ms_per_min": stalls[0],
        "compaction_stall_ms_per_min": stalls[1],
    }
    if pressure is not None:
        some, full = pressure
        fields["psi_some_avg10"] = some[0] if some else None
        fields["psi_some_avg60"] = some[1] if some else None
        fields["psi_full_avg10"] = full[0] if full else None
        fields["psi_full_avg60"] = full[1] if full else None
    if "oom_kill" in counters:
        fields["oom_kills_total"] = float(counters["oom_kill"])

    reset = False
    if previous is not None and max_gap is not None and t - previous.t > max_gap:
        # Too long since the last reading for a rate to mean anything.
        fields["gap"] = True
    elif previous is not None:
        dt = t - previous.t
        before = previous.counters
        rate, was_reset = _rate(
            _allocstall_total(before), _allocstall_total(counters), dt, 60.0
        )
        fields["reclaim_stalls_per_minute"] = rate
        reset = reset or was_reset
        for name, target in _PER_MINUTE.items():
            rate, was_reset = _rate(before.get(name), counters.get(name), dt, 60.0)
            fields[target] = rate
            reset = reset or was_reset
        for name, target in _PER_SECOND.items():
            rate, was_reset = _rate(before.get(name), counters.get(name), dt, 1.0)
            fields[target] = rate
            reset = reset or was_reset
    fields["counter_reset"] = reset
    return Reading(**fields)


def _ignored_the_mask(stats: Any) -> bool:
    """Whether a reply to ``include: [proc_pressure]`` carries anything else.

    A current agent reads only what is named, so GPUs, memory, disks or a CPU
    count in the answer mean the agent never looked at the mask.
    """
    return bool(
        stats.gpus
        or stats.disks
        or stats.processes
        or stats.HasField("cpu_count")
        or stats.HasField("memory")
    )


def _psi_pair(stats: Any) -> tuple[Any, Any] | None:
    """``((avg10, avg60), (avg10, avg60))`` from a ``NodeStats``, or ``None``."""
    if not stats.HasField("pressure"):
        return None
    pressure = stats.pressure

    def line(name: str) -> tuple[float, float] | None:
        if not pressure.HasField(name):
            return None
        value = getattr(pressure, name)
        return (float(value.avg10), float(value.avg60))

    return line("some"), line("full")


class SignalRing:
    """A bounded, in-memory window of readings for one node."""

    def __init__(self, size: int = RING_SIZE) -> None:
        self._readings: deque[Reading] = deque(maxlen=size)
        self._lock = threading.Lock()

    def append(
        self,
        t: float,
        counters: dict[str, int],
        pressure: Any,
        max_gap: float | None = None,
        stalls: tuple[float | None, float | None] = (None, None),
    ) -> Reading:
        with self._lock:
            previous = self._readings[-1] if self._readings else None
            reading = reading_from(t, counters, pressure, previous, max_gap, stalls)
            self._readings.append(reading)
            return reading

    def readings(self) -> list[Reading]:
        with self._lock:
            return list(self._readings)

    def __len__(self) -> int:
        with self._lock:
            return len(self._readings)


class SignalSampler:
    """One thread asking every registered node for its pressure on a timer.

    ``usage_history`` asks another question with the same thread, pool and
    bookkeeping: it overrides ``sample_node`` and ``snapshot``.
    """

    thread_name = "host-signals"
    #: What its readings are filed under in :mod:`metric_history`.
    history_kind = "signals"

    def __init__(
        self,
        interval: float = SAMPLE_INTERVAL_SECONDS,
        ring_size: int = RING_SIZE,
    ) -> None:
        self._interval = interval
        self._ring_size = ring_size
        self.history = metric_history.Recorder(self.history_kind)
        self._rings: dict[str, SignalRing] = {}
        self._status: dict[str, tuple[str, str] | None] = {}
        #: Why a node has no stall summaries (``None``: it has them).
        self._stalls: dict[str, str | None] = {}
        #: Beside the summaries: why compaction is not measured, and whether the
        #: probe is degraded (each ``None`` when all is well).
        self._stall_notes: dict[str, dict[str, str | None]] = {}
        #: What each node's memory guard said last. A node that did not answer
        #: keeps what it said (and the reading's age tells), one that is too
        #: old to have a guard has none: unknown, never "off".
        self._guards: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        #: When this window began. A restart makes a new sampler, so this is
        #: how the API says the series is not older than the process.
        self.started_at = _now()
        self._pool: ThreadPoolExecutor | None = None
        self._inflight: set[str] = set()
        self._slow: set[str] = set()
        self._pool_size = 0
        self._backoff: dict[str, float] = {}

    # -- lifecycle ------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name=self.thread_name, daemon=True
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
        self.history.flush()

    def _loop(self) -> None:
        while not self._stop.is_set():
            began = time.monotonic()
            try:
                self.sample_once()
                leadership.loop_pass(self.thread_name)
            except Exception as exc:  # noqa: BLE001 — one bad sweep is not the last
                leadership.loop_failed(self.thread_name, exc)
                warn_once(
                    logger,
                    ("sweep", self.thread_name),
                    "%s sweep failed: %s",
                    self.thread_name,
                    exc,
                )
            # The cadence is the interval from one sweep's start to the next's.
            self._stop.wait(max(0.0, self._interval - (time.monotonic() - began)))

    # -- sampling -------------------------------------------------------------

    def sample_once(self, services: Any | None = None) -> None:
        """Ask every registered node at once; forget the ones that are gone.

        Each ask runs on a bounded pool and is waited for at most
        ``CALL_TIMEOUT_SECONDS``: a node that is slow is reported as such for
        this tick while the rest are read on time. A call still running at the
        next tick is not started again.
        """
        if self._stop.is_set():
            return
        records = tools.node_stats._registry_nodes()
        resolve = tools.node_stats._services(services)
        keep: set[str] = set()
        started: dict[Any, str] = {}
        now = _now()
        pool = self._pool_for(len(records))
        for record in records:
            try:
                node_id = str(getattr(record, "id", "") or "")
                if not node_id:
                    continue
                keep.add(node_id)
                with self._lock:
                    if node_id in self._inflight or self._backoff.get(node_id, 0) > now:
                        continue
                node = tools.node_stats._node_for(record)
                # Marked before the submit so the worker's own clean-up cannot
                # run first and leave the mark behind; undone if there is no
                # future, so one bad record never freezes a node.
                with self._lock:
                    self._inflight.add(node_id)
                try:
                    future = pool.submit(self._ask, node_id, node, resolve)
                except Exception:
                    with self._lock:
                        self._inflight.discard(node_id)
                    raise
                started[future] = node_id
            except Exception as exc:  # noqa: BLE001 — one bad record, not the sweep
                logger.warning("%s: skipping a node record: %s", self.thread_name, exc)
        _done, late = wait(started, timeout=CALL_TIMEOUT_SECONDS)
        with self._lock:
            for future in late:
                # Slow is not unreachable: the last status stands, with a note.
                if started[future] in self._inflight:
                    self._slow.add(started[future])
        with self._lock:
            for gone in [k for k in self._rings if k not in keep]:
                del self._rings[gone]
            for gone in [k for k in self._status if k not in keep]:
                del self._status[gone]
            for gone in [k for k in self._stalls if k not in keep]:
                del self._stalls[gone]
                self._stall_notes.pop(gone, None)
                self._guards.pop(gone, None)
            for gone in [k for k in self._backoff if k not in keep]:
                del self._backoff[gone]

    def _pool_for(self, nodes: int) -> ThreadPoolExecutor:
        """A pool as wide as the fleet (capped), so no node waits behind another."""
        wanted = max(1, min(MAX_PARALLEL_NODES, nodes))
        with self._lock:
            if self._pool is None or wanted > self._pool_size:
                if self._pool is not None:
                    self._pool.shutdown(wait=False)
                self._pool = ThreadPoolExecutor(
                    max_workers=wanted, thread_name_prefix=self.thread_name
                )
                self._pool_size = wanted
            return self._pool

    def _ask(self, node_id: str, node: Any, resolve: Any) -> Reading | None:
        try:
            return self.sample_node(node_id, node, resolve)
        except Exception as exc:  # noqa: BLE001 — never lose the thread to one node
            logger.debug("%s: %s failed: %s", self.thread_name, node_id, exc)
            return None
        finally:
            with self._lock:
                self._inflight.discard(node_id)
                self._slow.discard(node_id)

    def sample_node(self, node_id: str, node: Any, resolve: Any) -> Reading | None:
        # The reading is as of the moment the question was asked, not of a
        # reply that may have been slow: that is the t its rates difference by.
        issued = _now()
        try:
            service = resolve(node)
            stats = service.get_node_stats(
                include=list(INCLUDE), stall_event_ms=config.memory_stall_event_ms
            )
        except Exception as exc:  # noqa: BLE001 — a silent node contributes nothing
            logger.debug("host signals: %s not asked: %s", node_id, exc)
            self._set_status(node_id, (REASON_UNREACHABLE, str(exc)[:200]))
            self._set_stalls(node_id, f"the node could not be asked: {str(exc)[:200]}")
            return None
        if _ignored_the_mask(stats):
            # An agent that predates ``include`` answers in full, and a full
            # answer carries no pressure: that is not psi=0, and not a sample.
            self._set_status(node_id, (REASON_AGENT_OLD, ""))
            self._set_stalls(node_id, STALLS_UNKNOWN)
            with self._lock:
                self._backoff[node_id] = _now() + OLD_AGENT_BACKOFF_SECONDS
            return None
        with self._lock:
            self._backoff.pop(node_id, None)
        self._set_guard(node_id, stats, service, node)
        pressure = _psi_pair(stats)
        counters = {k: int(v) for k, v in stats.vm_counters.items()}
        self._set_stalls(node_id, stalls_unavailable(stats))
        with self._lock:
            self._stall_notes[node_id] = {
                "compaction": stall_note(stats, "compaction"),
                "degraded": stall_note(stats, "degraded"),
            }
        if pressure is None and not counters:
            said = "; ".join(
                u for u in stats.unavailable if u.startswith(("pressure", "reclaim"))
            )
            self._set_status(node_id, (REASON_NO_DATA, said))
            return None
        self._set_status(node_id, None if pressure is not None else (REASON_NO_PSI, ""))
        reading = self._ring(node_id).append(
            issued,
            counters,
            pressure,
            GAP_FACTOR * self._interval,
            stall_rates(stats),
        )
        self.history.add(node_id, reading.to_dict())
        return reading

    def _ring(self, node_id: str) -> SignalRing:
        with self._lock:
            ring = self._rings.get(node_id)
            if ring is None:
                ring = SignalRing(self._ring_size)
                self._rings[node_id] = ring
            return ring

    def _set_stalls(self, node_id: str, reason: str | None) -> None:
        """Why the node has no stall summaries now (``None``: it has them). A
        failed or unanswered sample says so rather than keeping the last
        answer's availability."""
        with self._lock:
            self._stalls[node_id] = reason
            if reason is not None:
                self._stall_notes.pop(node_id, None)

    def _set_guard(
        self, node_id: str, stats: Any, service: Any, node: Any = None
    ) -> None:
        """Keep what the node's guard said, and make it what the setting says.

        The mode is compared with the one the node reports and a typed command
        is sent only when they differ: the first answer after a node connects
        does it, a change in Settings does it, and a node that already has the
        mode is not written to. An agent that answers with no guard at all is
        one that needs updating, which is not the same as a guard that is off.
        """
        now = _now()
        if not stats.HasField("memory_guard"):
            with self._lock:
                self._guards[node_id] = {
                    "mode": None,
                    "state": GUARD_AGENT_OLD,
                    "reason": GUARD_AGENT_OLD_REASON,
                    "locked": False,
                    "at": now,
                }
            return
        g = stats.memory_guard
        fact = g
        wanted = config.memory_guard
        refusal = None
        loading = _loading_here(node) if wanted == "stop" else None
        # The mode is written when it differs, and in stop mode the runs that
        # are still loading are told every sample: the guard believes that for
        # half a minute and treats every run as serving after it.
        if g.mode != wanted or loading is not None:
            try:
                fact = service.set_memory_guard(wanted, loading)
            except Exception as exc:  # noqa: BLE001 — the next sample tries again
                logger.debug("memory guard: %s not set: %s", node_id, exc)
                # The node's own words, shown where the mode is shown.
                refusal = f"The node did not take the mode '{wanted}': {exc}"
        if refusal is None and fact.mode != wanted:
            # Answered, and still not on what Settings says: say so.
            refusal = (
                f"Settings asks for '{wanted}' and this node is on "
                f"'{fact.mode}'; it did not take it."
            )
        reason = refusal or fact.reason or None
        with self._lock:
            self._guards[node_id] = {
                "mode": fact.mode or None,
                "wanted": wanted,
                "state": fact.state,
                "reason": reason,
                "locked": bool(fact.locked),
                "more_warns": int(fact.more_warns),
                "last_warn_ms": int(fact.last_warn_unix_ms) or None,
                "dropped": {
                    "samples": int(fact.dropped_samples),
                    "verdicts": int(fact.dropped_verdicts),
                    "events": int(fact.dropped_events),
                },
                "at": now,
            }

    def _set_status(self, node_id: str, status: tuple[str, str] | None) -> None:
        with self._lock:
            self._status[node_id] = status

    # -- reading --------------------------------------------------------------

    def guard(self, node_id: str) -> dict[str, Any] | None:
        """What the node's memory guard last said, with its age; ``None`` for a
        node never asked."""
        with self._lock:
            guard = dict(self._guards.get(node_id) or {}) or None
            status = self._status.get(node_id)
        return _guard_view(guard, status)

    def snapshot(
        self, node_id: str, window: float | None = None, since: float | None = None
    ) -> dict[str, Any]:
        """Everything the API says about one node's signals window."""
        with self._lock:
            ring = self._rings.get(node_id)
            known = node_id in self._status
            status = self._status.get(node_id)
            slow = node_id in self._slow
            stalls_known = node_id in self._stalls
            stalls_reason = self._stalls.get(node_id)
            notes = dict(self._stall_notes.get(node_id) or {})
            guard = dict(self._guards.get(node_id) or {}) or None
        readings = ring.readings() if ring is not None else []
        # ``since`` is asked by a page that holds the live readings already.
        step = (
            self.history.stored_step(
                window, [(node_id, readings[0].t if readings else None)]
            )
            if window and since is None
            else None
        )
        if window is not None and window > 0:
            floor = _now() - window
            readings = [r for r in readings if r.t >= floor]
        if since is not None:
            readings = [r for r in readings if r.t > since]
        if not known:
            available, reason, detail = False, REASON_NO_SAMPLE, None
        elif status is None:
            available, reason, detail = True, None, None
        else:
            available, reason, detail = False, status[0], status[1] or None
        detail = detail or REASON_DETAIL.get(reason or "")
        if slow:
            detail = f"{detail} ({SLOW_DETAIL})" if detail else SLOW_DETAIL
        return {
            "node_id": node_id,
            "available": available,
            "reason": reason,
            "detail": detail,
            "sample_interval_seconds": self._interval,
            # Seconds one point covers, or null for the readings themselves.
            "step_seconds": step,
            "retention_seconds": metric_history.RETENTION_SECONDS,
            "started_at": self.started_at,
            # The helper's reclaim probe, which has its own availability: a node
            # can have pressure and no stall summaries (#256). Never a zero for
            # a probe that is not there.
            "stalls": {
                "available": stalls_known and stalls_reason is None,
                "reason": stalls_reason if stalls_known else REASON_NO_SAMPLE,
                "compaction": notes.get("compaction"),
                "degraded": notes.get("degraded"),
            },
            # The node's memory guard, or None from an agent that has none.
            "memory_guard": _guard_view(guard, status),
            "series": (
                self.history.series(node_id, window, step)
                if window and step
                else [r.to_dict() for r in readings]
            ),
        }


GUARD_AGENT_OLD = "agent_old"
GUARD_AGENT_OLD_REASON = (
    "This node's agent is too old to have the memory guard; update the agent."
)


def _loading_here(node: Any) -> list[str]:
    """The runs with a rank on ``node`` that have not been seen ready: what the
    node's guard is told is loading. A run is loading from the moment it is
    asked for until its readiness is observed (``ready_at``); never from how
    old it is or how its memory moves."""
    from spark_pulse import tools

    address = str(getattr(node, "address", "") or "")
    found: list[str] = []
    try:
        records = tools.deployment_records.load() or []
    except Exception:  # noqa: BLE001 — told nothing, the guard assumes serving
        return found
    for record in records:
        if str(record.get("status") or "").lower() not in ("pulling", "starting"):
            continue
        if record.get("ready_at"):
            continue
        ranks = record.get("ranks") or [{"node": n} for n in record.get("nodes") or []]
        if any(str(r.get("node") or "") == address for r in ranks):
            found.append(str(record.get("id") or ""))
    return sorted(i for i in found if i)


def _guard_view(guard: dict[str, Any] | None, status: Any) -> dict[str, Any] | None:
    """What the API says of a node's guard: its last state, how old that is and
    whether the node is silent now, so a node that cannot be asked never shows
    a bare ``watching``. ``None`` is a node never asked."""
    if guard is None:
        return None
    shown = {k: v for k, v in guard.items() if k != "at"}
    shown["age_seconds"] = max(0.0, round(_now() - guard["at"], 1))
    shown["last_known"] = bool(status) and status[0] == REASON_UNREACHABLE
    return shown


# ── Module singleton ─────────────────────────────────────────────────────────

_sampler: SignalSampler | None = None
_sampler_lock = threading.Lock()


def get_sampler() -> SignalSampler:
    global _sampler
    with _sampler_lock:
        if _sampler is None:
            _sampler = SignalSampler()
        return _sampler


def start_sampler() -> SignalSampler:
    sampler = get_sampler()
    sampler.start()
    return sampler


def stop_sampler() -> None:
    """Stop the sampler and drop it, so the next start is a fresh window."""
    global _sampler
    with _sampler_lock:
        sampler, _sampler = _sampler, None
    if sampler is not None:
        sampler.stop()


def snapshot(
    node_id: str, window: float | None = None, since: float | None = None
) -> dict[str, Any]:
    return get_sampler().snapshot(node_id, window, since)
