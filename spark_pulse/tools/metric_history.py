"""What the samplers read, kept for a month in fewer and fewer points.

The three samplers (:mod:`usage_history`, :mod:`host_signals`,
:mod:`engine_metrics`) hold their last hour in memory at full detail. Each hands
every reading to a :class:`Recorder` as well, which keeps two tiers in the
database:

* **a point a minute** for :data:`FINE_KEEP_SECONDS` (two days),
* **a point every fifteen minutes** for :data:`RETENTION_SECONDS` (30 days).

So a node or a run costs at most :data:`FINE_KEEP_SECONDS` / 60 plus
:data:`RETENTION_SECONDS` / 900 rows for each kind of reading, however long the
control plane runs.

**A point is a mean with its low and its peak.** An average alone would hide the
ten seconds a GPU spent at 90 degrees, which is what somebody looking at last
night is after. All three have the shape of the reading they came from.

**Unknown stays unknown.** A figure nobody reported in the minute is ``None`` in
its point, and a minute with no reading has no point: silence is a hole in the
series, never a zero.

**An answer has one resolution.** :func:`step_for` picks the step by the window,
so that a month and six hours are both a few hundred points. A window of an hour
or less is answered from memory, except after a restart, when the database still
holds what the memory lost.

Real-only: a table, the same code in both modes.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterable

from sqlalchemy import JSON, BigInteger, Index, Integer, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope
from spark_pulse.logging_setup import warn_once

logger = logging.getLogger(__name__)

#: Seconds one point covers: as written, and once it is :data:`FINE_KEEP_SECONDS` old.
FINE_STEP = 60
COARSE_STEP = 900

FINE_KEEP_SECONDS = 2 * 86400
RETENTION_SECONDS = 30 * 86400

#: The longest window answered from the samplers' own memory.
LIVE_SECONDS = 3600

#: The steps an answer can have. Every one from 1800 up is a whole number of
#: coarse points; the others are only reached by windows the fine tier covers.
STEPS = (60, 300, 1800, 7200)
MAX_POINTS = 400

#: At most this often per process the old points are folded and dropped.
SWEEP_INTERVAL = 300.0

#: What names one of several GPUs or ports inside a reading.
_IDENTITY = ("uuid", "hca")

_sweep_lock = threading.Lock()
_last_sweep = 0.0


def _now() -> float:
    """The clock, as a module hook so a test moves it without touching ``time``."""
    return time.time()


class MetricPointRow(Base):
    """One subject's readings over one step."""

    __tablename__ = "metric_points"

    #: ``usage`` | ``signals`` | ``engine``
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    #: A node's id, or a deployment's.
    subject: Mapped[str] = mapped_column(String(128), primary_key=True)
    step: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: Epoch seconds at which the step begins.
    t: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    #: ``{n, avg, low, peak}``: how many readings, and three of their shape.
    data: Mapped[dict[str, Any]] = mapped_column(JSON)

    __table_args__ = (Index("ix_metric_points_step_t", "step", "t"),)


# ── Folding readings into one ────────────────────────────────────────────────


def _is_last(key: str) -> bool:
    """A counter, a capacity or a link's speed: the latest is the one to keep."""
    return key.endswith("_total") or key == "speed"


def _fold(values: list[Any], weights: list[int], how: str, key: str = "") -> Any:
    """One value out of several of the same field. ``how``: avg | low | peak."""
    present = [(v, w) for v, w in zip(values, weights) if v is not None]
    if not present:
        return None
    found = [v for v, _ in present]
    first = found[0]
    if isinstance(first, bool):
        return any(found)
    if isinstance(first, (int, float)):
        if _is_last(key):
            return found[-1]
        if how == "low":
            return min(found)
        if how == "peak":
            return max(found)
        total = sum(w for _, w in present)
        return round(sum(v * w for v, w in present) / total, 4)
    if isinstance(first, dict):
        return _fold_dicts(present, how)
    if isinstance(first, list):
        named: dict[str, list[tuple[dict[str, Any], int]]] = {}
        for items, weight in present:
            for item in items:
                name = next((str(item[k]) for k in _IDENTITY if k in item), "")
                named.setdefault(name, []).append((item, weight))
        return [_fold_dicts(group, how) for group in named.values()]
    return found[-1]


def _fold_dicts(present: list[tuple[dict[str, Any], int]], how: str) -> dict[str, Any]:
    keys = dict.fromkeys(k for item, _ in present for k in item)
    weights = [w for _, w in present]
    out = {}
    for key in keys:
        if how != "avg" and _is_last(key):
            continue
        value = _fold([item.get(key) for item, _ in present], weights, how, key)
        # The low and the peak are of figures; the rest is said once, in avg.
        if how != "avg" and (value is None or isinstance(value, bool)):
            continue
        out[key] = value
    return out


def _point(reading: dict[str, Any]) -> dict[str, Any]:
    """One reading as the point it would be alone. ``gap`` says no rate was
    known across a silence, which a point that averages what is known is not."""
    body = {k: v for k, v in reading.items() if k not in ("t", "gap")}
    return {"n": 1, "avg": body, "low": body, "peak": body}


def fold(points: list[dict[str, Any]]) -> dict[str, Any]:
    """Several points as one, each weighing as many readings as it holds."""
    weights = [int(p["n"]) for p in points]
    return {
        "n": sum(weights),
        **{
            how: _fold_dicts([(p[how], w) for p, w in zip(points, weights)], how)
            for how in ("avg", "low", "peak")
        },
    }


def step_for(window: float) -> int:
    """The finest step that answers ``window`` in :data:`MAX_POINTS` points."""
    return next((s for s in STEPS if window / s <= MAX_POINTS), STEPS[-1])


# ── The table ────────────────────────────────────────────────────────────────

_Key = tuple[str, str, int, int]


def _store(db: Any, key: _Key, points: list[dict[str, Any]]) -> None:
    """Write a point, folded into the one already there (a restart in the middle
    of a minute, or a slow node's late reading)."""
    row = db.get(MetricPointRow, key)
    if row is not None:
        row.data = fold([row.data, *points])
        return
    kind, subject, step, t = key
    db.add(
        MetricPointRow(kind=kind, subject=subject, step=step, t=t, data=fold(points))
    )


def sweep(now: float | None = None) -> None:
    """Fold what left the fine tier into the coarse one, and drop the expired."""
    moment = _now() if now is None else now
    edge = int((moment - FINE_KEEP_SECONDS) // COARSE_STEP * COARSE_STEP)
    old = (MetricPointRow.step == FINE_STEP, MetricPointRow.t < edge)
    with session_scope() as db:
        groups: dict[_Key, list[dict[str, Any]]] = {}
        for row in db.scalars(select(MetricPointRow).where(*old)):
            start = row.t // COARSE_STEP * COARSE_STEP
            groups.setdefault((row.kind, row.subject, COARSE_STEP, start), []).append(
                row.data
            )
        for key, points in groups.items():
            _store(db, key, points)
        db.execute(delete(MetricPointRow).where(*old))
        db.execute(
            delete(MetricPointRow).where(MetricPointRow.t < moment - RETENTION_SECONDS)
        )


def _sweep_if_due() -> None:
    global _last_sweep
    moment = time.monotonic()
    with _sweep_lock:
        if _last_sweep and moment - _last_sweep < SWEEP_INTERVAL:
            return
        _last_sweep = moment
        sweep()


class Recorder:
    """One sampler's readings on their way to the database, and back.

    The minute being filled is in memory; it is written when a reading of a
    later one arrives, and by :meth:`flush` when the sampler stops.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._lock = threading.Lock()
        self._filling: dict[tuple[str, int], list[dict[str, Any]]] = {}

    def add(self, subject: str, reading: dict[str, Any]) -> None:
        """Take one reading. Never raises: a database that cannot be written
        costs the history its points and the sampler nothing."""
        minute = int(reading["t"] // FINE_STEP * FINE_STEP)
        with self._lock:
            self._filling.setdefault((subject, minute), []).append(_point(reading))
            full = {
                key: self._filling.pop(key)
                for key in [k for k in self._filling if k[1] < minute]
            }
        self._write(full)

    def flush(self) -> None:
        with self._lock:
            full, self._filling = self._filling, {}
        self._write(full)

    def _write(self, full: dict[tuple[str, int], list[dict[str, Any]]]) -> None:
        if not full:
            return
        try:
            for attempt in (1, 2):
                try:
                    with session_scope() as db:
                        for (subject, minute), points in full.items():
                            key = (self.kind, subject, FINE_STEP, minute)
                            _store(db, key, points)
                    break
                except IntegrityError:
                    # Written by somebody else since it was looked for.
                    if attempt == 2:
                        raise
            _sweep_if_due()
        except Exception as exc:  # noqa: BLE001 — see add()
            warn_once(
                logger,
                ("metric-history", self.kind),
                "%s history not written: %s",
                self.kind,
                exc,
            )

    def forget(self, subject: str) -> None:
        """Drop everything kept of a subject that was deleted."""
        with self._lock:
            for key in [k for k in self._filling if k[0] == subject]:
                del self._filling[key]
        try:
            with session_scope() as db:
                db.execute(
                    delete(MetricPointRow).where(
                        MetricPointRow.kind == self.kind,
                        MetricPointRow.subject == subject,
                    )
                )
        except Exception as exc:  # noqa: BLE001 — it expires on its own
            logger.warning("%s history of %s not dropped: %s", self.kind, subject, exc)

    # -- reading --------------------------------------------------------------

    def stored_step(
        self, window: float, live_from: Iterable[tuple[str, float | None]]
    ) -> int | None:
        """The step to answer ``window`` with, or ``None`` for the live readings.

        ``live_from`` names each subject with the time of its oldest reading in
        memory: an hour or less comes from memory unless the database knows an
        earlier part of it, as it does after a restart.
        """
        step = step_for(window)
        if window > LIVE_SECONDS:
            return step
        now = _now()
        for subject, first in live_from:
            before = (now if first is None else first) - FINE_STEP
            query = select(MetricPointRow.t).where(
                MetricPointRow.kind == self.kind,
                MetricPointRow.subject == subject,
                MetricPointRow.step == FINE_STEP,
                MetricPointRow.t >= now - window,
                MetricPointRow.t < before,
            )
            with session_scope() as db:
                if db.scalars(query.limit(1)).first() is not None:
                    return step
        return None

    def series(self, subject: str, window: float, step: int) -> list[dict[str, Any]]:
        """The points of ``window``, oldest first: the mean's fields, with
        ``low`` and ``peak`` beside them and ``t`` the middle of the step."""
        now = _now()
        floor = now - window
        query = select(MetricPointRow.t, MetricPointRow.data).where(
            MetricPointRow.kind == self.kind,
            MetricPointRow.subject == subject,
            MetricPointRow.step.in_((FINE_STEP, COARSE_STEP)),
            MetricPointRow.t >= floor,
        )
        with session_scope() as db:
            kept = [(int(t), data) for t, data in db.execute(query)]
        with self._lock:
            for (name, minute), points in self._filling.items():
                if name == subject and minute >= floor:
                    kept.extend((minute, p) for p in points)
        groups: dict[int, list[dict[str, Any]]] = {}
        for t, data in sorted(kept, key=lambda k: k[0]):
            groups.setdefault(t // step * step, []).append(data)
        out = []
        for start, points in groups.items():
            whole = fold(points)
            out.append(
                {
                    "t": min(start + step / 2, now),
                    **whole["avg"],
                    "low": whole["low"],
                    "peak": whole["peak"],
                }
            )
        return out
