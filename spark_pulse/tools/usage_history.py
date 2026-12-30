"""What each node's GPU and memory were doing, now and over the last month.

The live stats (:mod:`node_stats`) answer "now", and only while a page is open.
This keeps the last hour in memory at full detail and hands every reading to
:mod:`metric_history` for the days before it, so an operator who opens a page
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
* **A port's rate is differenced from its byte counters.** RDMA bypasses the
  network stack, so the HCA's count and the interface's are added; when either is
  unread, the total is unknown rather than half of it. A counter that went
  backwards (a reboot), or a silence, gives no rate for that interval.
* A restart empties the memory, and ``started_at`` says when it began; the points
  in the database stay.

Real-only, like :mod:`host_signals`: it reaches every node through the switch.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

from spark_pulse import tools
from spark_pulse.tools import host_signals, metric_history

logger = logging.getLogger(__name__)

#: Seconds between samples of every node.
SAMPLE_INTERVAL_SECONDS = 10.0

#: Readings kept per node: an hour at the interval above.
RING_SIZE = 360

#: The sections of ``GetNodeStats`` this sampler asks for.
INCLUDE = ("gpus", "memory", "fabric", "load")

MIB = 1024 * 1024


@dataclass(frozen=True)
class UsageReading:
    """One instant on one node. ``None`` is "the node did not say"."""

    t: float
    #: Host memory in use and in all, in megabytes.
    memory_used: int | None = None
    memory_total: int | None = None
    #: How busy the CPUs were since the last reading, in percent: all the cores
    #: together, and the busiest one. ``None`` from an agent that does not say.
    cpu: float | None = None
    cpu_busiest_core: float | None = None
    #: The hottest sensor of the node in degrees Celsius, beside the GPU's own.
    hottest_sensor: float | None = None
    gpus: list[dict[str, Any]] = field(default_factory=list)
    #: The RoCE ports with a link, with their rates in Gbit/s. ``None`` from an
    #: agent that does not read them.
    fabric: list[dict[str, Any]] | None = None
    #: Each port's cumulative ``(sent, received)`` counts, and the node's uptime
    #: in milliseconds when it read them: what the next rate is made from.
    counters: dict[str, tuple[Any, Any]] = field(default_factory=dict)
    uptime_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        del data["counters"], data["uptime_ms"]
        return data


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


def _counts(port: Any, way: str) -> tuple[int, ...] | None:
    """What a port has sent (``tx``) or received (``rx``) in bytes, one count
    for RDMA and one for the kernel's own traffic; ``None`` when either is
    unread. A port with no interface has nothing but RDMA to carry."""
    names = [f"rdma_{way}_bytes"]
    if port.netdev:
        names.append(f"net_{way}_bytes")
    if not all(port.HasField(name) for name in names):
        return None
    return tuple(int(getattr(port, name)) for name in names)


def _gbps(
    before: tuple[int, ...] | None, now: tuple[int, ...] | None, dt: float
) -> float | None:
    if before is None or now is None or len(before) != len(now) or dt <= 0:
        return None
    # Each on its own: a reset of one is hidden in the sum by the other's growth.
    if any(new < old for old, new in zip(before, now)):
        return None
    return round((sum(now) - sum(before)) * 8 / dt / 1e9, 3)


def reading_from(
    t: float,
    stats: Any,
    previous: UsageReading | None = None,
    max_gap: float = host_signals.GAP_FACTOR * SAMPLE_INTERVAL_SECONDS,
) -> UsageReading:
    """Build a reading from one node's answer and the reading before it."""
    used = total = None
    if stats.HasField("memory") and stats.memory.total_bytes > 0:
        used = int(stats.memory.used_bytes // MIB)
        total = int(stats.memory.total_bytes // MIB)
    fabric = None
    counters = {}
    uptime_ms = 0
    if stats.HasField("fabric"):
        uptime_ms = int(stats.fabric.uptime_ms)
        before: dict[str, tuple[Any, Any]] = {}
        dt = 0.0
        if previous is not None and t - previous.t <= max_gap:
            before = previous.counters
            # By the node's clock, which a slow answer does not stretch. Less
            # than before is a reboot, and no rate.
            dt = (uptime_ms - previous.uptime_ms) / 1000
        fabric = []
        for port in stats.fabric.ports:
            sent, received = _counts(port, "tx"), _counts(port, "rx")
            counters[port.hca] = (sent, received)
            if not port.is_up:
                continue
            old = before.get(port.hca, (None, None))
            fabric.append(
                {
                    "hca": port.hca,
                    "netdev": port.netdev,
                    "speed": (
                        port.speed_mbps / 1000 if port.HasField("speed_mbps") else None
                    ),
                    "tx": _gbps(old[0], sent, dt),
                    "rx": _gbps(old[1], received, dt),
                }
            )
    return UsageReading(
        t=t,
        memory_used=used,
        memory_total=total,
        cpu=tools.node_stats._percent(stats, "cpu_percent"),
        cpu_busiest_core=tools.node_stats._percent(stats, "cpu_busiest_core_percent"),
        hottest_sensor=(
            round(stats.hottest_sensor_celsius, 1)
            if stats.HasField("hottest_sensor_celsius")
            else None
        ),
        gpus=[_gpu(gpu) for gpu in stats.gpus],
        fabric=fabric,
        counters=counters,
        uptime_ms=uptime_ms,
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
    history_kind = "usage"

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
        with self._lock:
            ring = self._rings.setdefault(node_id, deque(maxlen=self._ring_size))
            previous = ring[-1] if ring else None
        # One call per node is in flight at a time, so nothing else appends.
        reading = reading_from(
            issued, stats, previous, host_signals.GAP_FACTOR * self._interval
        )
        self._set_status(node_id, _unread(stats, reading))
        if (
            reading.memory_total is None
            and reading.cpu is None
            and not (reading.gpus or reading.fabric)
        ):
            # It answered and had nothing to say: no point to draw.
            return None
        with self._lock:
            ring.append(reading)
        self.history.add(node_id, reading.to_dict())
        return reading

    def snapshot(  # type: ignore[override]
        self,
        node_id: str,
        window: float | None = None,
        since: float | None = None,
        step: int | None = None,
    ) -> dict[str, Any]:
        """One node's readings, and whether it is being read now. With ``step``
        they are the stored points of ``window``."""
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
            "series": (
                self.history.series(node_id, window, step)
                if window is not None and step is not None
                else [r.to_dict() for r in readings]
            ),
        }

    def oldest(self, node_id: str) -> float | None:
        """When the first reading in memory was taken."""
        with self._lock:
            ring = self._rings.get(node_id)
            return ring[0].t if ring else None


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
        i
        for record in tools.node_stats._registry_nodes()
        if (i := str(getattr(record, "id", "") or "")) and node_id in ("", i)
    ]
    # ``since`` is asked by a page that holds the live readings already.
    step = (
        sampler.history.stored_step(window, [(i, sampler.oldest(i)) for i in ids])
        if window is not None and since is None
        else None
    )
    return {
        # The control plane's clock, which the readings are stamped with: how
        # long ago the last one was, whatever the browser's clock says.
        "now": host_signals._now(),
        "sample_interval_seconds": sampler._interval,
        # Seconds one point covers, or null for the readings themselves.
        "step_seconds": step,
        "retention_seconds": metric_history.RETENTION_SECONDS,
        "started_at": sampler.started_at,
        "nodes": [sampler.snapshot(i, window, since, step) for i in ids],
    }
