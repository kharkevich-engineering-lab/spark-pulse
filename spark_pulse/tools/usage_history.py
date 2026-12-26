"""What each node's GPU and memory were doing, as a one hour series.

The live stats (:mod:`node_stats`) answer "now", and only while a page is open.
This keeps the last hour on the control plane, so an operator who opens a page
after something happened still sees it: per GPU the utilization, temperature,
power and (on a card with memory of its own) memory, and per node the memory in
use.

The thread, the pool and the per-node bookkeeping are the pressure sampler's
(:class:`host_signals.SignalSampler`); what differs is the question, the reading
and the answer. It is a sampler of its own because the pressure one must never
make an agent read the GPU: on a node without the NVML sensor that starts
``nvidia-smi``, which is why this one asks less often.

* **A node that cannot be asked adds no reading, never a zero,** and keeps the
  ones it had. ``now`` in the answer is what lets a page show the silence since.
* **A reading a device does not have is ``None``.** A GB10 has no memory of its
  own to report, and a Mac no temperature.
* In memory only: a restart empties it, and ``started_at`` says when it began.

Real-only, like :mod:`host_signals`: it reaches every node through the switch.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

from spark_pulse import tools
from spark_pulse.tools import host_signals

logger = logging.getLogger(__name__)

#: Seconds between samples of every node.
SAMPLE_INTERVAL_SECONDS = 10.0

#: Readings kept per node: an hour at the interval above.
RING_SIZE = 360

#: The sections of ``GetNodeStats`` this sampler asks for.
INCLUDE = ("gpus", "memory")

MIB = 1024 * 1024


@dataclass(frozen=True)
class UsageReading:
    """One instant on one node. ``None`` is "the node did not say"."""

    t: float
    #: Host memory in use and in all, in megabytes.
    memory_used: int | None = None
    memory_total: int | None = None
    gpus: list[dict[str, Any]] = field(default_factory=list)


def _gpu(stat: Any) -> dict[str, Any]:
    """The four figures of one GPU that are worth a line, absent as ``None``."""
    block = tools.node_stats._gpu(stat)
    own = block["memory_supported"] and stat.HasField("memory_used_bytes")
    return {
        "uuid": block["uuid"],
        "utilization": block["utilization"],
        "temperature": block["temperature"],
        "power": block["power_draw"],
        "memory_used": block["memory_used"] if own else None,
        "memory_total": block["memory_total"] if own else None,
    }


def reading_from(t: float, stats: Any) -> UsageReading:
    """Build a reading from one node's answer."""
    used = total = None
    if stats.HasField("memory") and stats.memory.total_bytes > 0:
        used = int(stats.memory.used_bytes // MIB)
        total = int(stats.memory.total_bytes // MIB)
    return UsageReading(
        t=t,
        memory_used=used,
        memory_total=total,
        gpus=[_gpu(gpu) for gpu in stats.gpus],
    )


def _unread(stats: Any, reading: UsageReading) -> tuple[str, str] | None:
    """Why the node's answer has no GPU or no memory, or ``None`` when it has.

    A read that failed is not a quiet node: the page says it in the agent's own
    words beside the lines that stopped.
    """
    missing = []
    if not reading.gpus:
        missing.append("GPUs:")
    if reading.memory_total is None:
        missing.append("memory:")
    said = [u for u in stats.unavailable if u.startswith(tuple(missing))]
    if said or len(missing) == 2:
        return host_signals.REASON_NO_DATA, "; ".join(said)
    return None


class UsageSampler(host_signals.SignalSampler):
    """One thread asking every registered node what its GPU and memory do."""

    thread_name = "usage-history"

    def __init__(
        self,
        interval: float = SAMPLE_INTERVAL_SECONDS,
        ring_size: int = RING_SIZE,
    ) -> None:
        super().__init__(interval, ring_size)
        self._rings: dict[str, deque[UsageReading]] = {}  # type: ignore[assignment]

    def sample_node(  # type: ignore[override]
        self, node_id: str, node: Any, resolve: Any
    ) -> UsageReading | None:
        # As of when the question was asked, like the pressure readings.
        issued = host_signals._now()
        try:
            stats = resolve(node).get_node_stats(include=list(INCLUDE))
        except Exception as exc:  # noqa: BLE001 — a silent node contributes nothing
            logger.debug("usage history: %s not asked: %s", node_id, exc)
            self._set_status(node_id, (host_signals.REASON_UNREACHABLE, str(exc)[:200]))
            return None
        reading = reading_from(issued, stats)
        self._set_status(node_id, _unread(stats, reading))
        if reading.memory_total is None and not reading.gpus:
            # It answered and had nothing to say: no point to draw.
            return None
        with self._lock:
            ring = self._rings.setdefault(node_id, deque(maxlen=self._ring_size))
            ring.append(reading)
        return reading

    def snapshot(  # type: ignore[override]
        self, node_id: str, window: float | None = None, since: float | None = None
    ) -> dict[str, Any]:
        """One node's readings, and whether it is being read now."""
        with self._lock:
            readings = list(self._rings.get(node_id, ()))
            known = node_id in self._status
            status = self._status.get(node_id)
        if window is not None:
            floor = host_signals._now() - window
            readings = [r for r in readings if r.t >= floor]
        if since is not None:
            readings = [r for r in readings if r.t > since]
        if not known:
            reason, detail = host_signals.REASON_NO_SAMPLE, None
        elif status is None:
            reason, detail = None, None
        else:
            reason, detail = status[0], status[1] or None
        return {
            "id": node_id,
            "available": reason is None,
            "reason": reason,
            "detail": detail,
            "series": [asdict(r) for r in readings],
        }


# ── Module singleton ─────────────────────────────────────────────────────────

_sampler: UsageSampler | None = None
_sampler_lock = threading.Lock()


def get_sampler() -> UsageSampler:
    global _sampler
    with _sampler_lock:
        if _sampler is None:
            _sampler = UsageSampler()
        return _sampler


def start_sampler() -> UsageSampler:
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
    window: float | None = None, since: float | None = None, node_id: str = ""
) -> dict[str, Any]:
    """Every registered node's series, or one node's when ``node_id`` names it."""
    sampler = get_sampler()
    ids = [
        str(getattr(record, "id", "") or "")
        for record in tools.node_stats._registry_nodes()
    ]
    return {
        # The control plane's clock, which the readings are stamped with: how
        # long ago the last one was, whatever the browser's clock says.
        "now": host_signals._now(),
        "sample_interval_seconds": sampler._interval,
        "window_seconds": sampler._interval * sampler._ring_size,
        "started_at": sampler.started_at,
        "nodes": [
            sampler.snapshot(i, window, since)
            for i in ids
            if i and (not node_id or i == node_id)
        ],
    }
