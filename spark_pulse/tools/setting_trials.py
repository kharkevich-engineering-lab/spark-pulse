"""Measuring a node setting before and after, on a run that already serves.

The person picks a run that is serving and a setting (today: a GB10's graphics
clock limit). The measurement starts nothing: it benchmarks that run nine
times, a warm-up that is thrown away and then A B B A B A A B, where A is the
setting as it was and B the one being tried, and says in one sentence whether
decode speed was faster, slower or made no measurable difference, with
temperature and power beside it. The order puts both conditions at the same
mean time, so a steady drift cancels; each leg is one reading (its requests are
not independent samples); the noise is judged from what the eight legs leave
over after the drift is fitted. At 1% noise between legs it finds a 3% change
in speed eight times in ten, and wrongly calls one less than one time in twenty
for the three figures together. Other traffic on the engine voids a leg: it is
run once more, and a second one ends the trial with "too much other traffic to
tell". Real users of that run feel it: the benchmark's
requests share its engine and the clock changes underneath it. The page says so
before the click.

A run can span several nodes (the owner's main one spans two Sparks), and a
clock limit on one of them only moves the speed of the run if every node has
it. So the setting is set, sampled and restored on **every node of the run**,
all or nothing: a node that cannot be limited refuses the trial before it
starts, and one that fails midway sends the nodes already changed back.

The rules that hold it together:

* **The setting goes back, if it is still ours.** The value each node had is in
  the record before anything changes, and so is the value the trial last set
  there. Whatever ends a trial short (cancel, failure, a restart of the control
  plane) reads the node first and puts the original back only where the value is
  still what the trial set; a node somebody else has changed since is left as it
  is, and the record says so. A restore that cannot be made (node unreachable)
  stays owed and the leader loop retries it until it lands.
* **A completed trial leaves the setting as B** and asks: keep it, or undo. Both
  are stored on the server. Undo has the same read-first condition.
* **One trial per node and per run**, by a unique key written in the same
  transaction as the record, not a check followed by an insert.
* **Records move forward only.** A trial's status goes from running to one end
  and never back, and nothing that arrives late (a sampler's heartbeat, a leg
  that finished after a cancel) can write a cancelled trial back to running.
  Writes are single-row read-modify-writes under a row lock.
* **Cancel stops the leg in flight**, from any replica: it marks the record and
  the benchmark, and the process running the leg ends the tool.
* **Unknown is not zero.** A figure a node did not report is absent from the
  verdict.

The benchmark is the ordinary one (``tools.benchmarking``) so each leg is on the
Benchmarks page and the four can be put side by side on the compare page.
"""

from __future__ import annotations

import logging
import math
import os
import statistics
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import JSON, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope

logger = logging.getLogger(__name__)


class _Switched:
    """``spark_pulse.tools`` as the switch made it, looked up when used."""

    def __getattr__(self, name: str) -> Any:
        from spark_pulse import tools as package  # noqa: PLC0415

        return getattr(package, name)


tools = _Switched()

RUNNING = "running"
COMPLETED = "completed"
CANCELLED = "cancelled"
ERROR = "error"
INTERRUPTED = "interrupted"
#: A trial that no longer measures.
FINISHED = frozenset({COMPLETED, CANCELLED, ERROR, INTERRUPTED})
#: Where a status may go. Nothing leaves an end.
TRANSITIONS: dict[str, frozenset[str]] = {
    RUNNING: FINISHED,
    COMPLETED: frozenset(),
    CANCELLED: frozenset(),
    ERROR: frozenset(),
    INTERRUPTED: frozenset(),
}
#: Fields only a running trial may change: a late write cannot touch an ended one.
LIVE_FIELDS = frozenset({"step", "heartbeat_at", "legs", "current_benchmark_id"})

#: What each leg is: A the setting as it was, B the one tried.
#: The first leg is thrown away (a cold engine and cache, a GPU not yet warm);
#: the eight after it go A B B A B A A B, which puts both conditions at the same
#: mean time so a steady drift over the trial cancels.
PLAN = ("W", "A", "B", "B", "A", "B", "A", "A", "B")
MEASURED = PLAN[1:]
#: Degrees of freedom left to judge the noise: eight legs, three terms fitted.
DF = 5
#: Not less than this share of a reading is called noise (a spread of exactly
#: nothing is a rounded figure, not a quiet GPU).
FLOOR = 0.001
#: A GPU's temperature has settled this long after a change; a shorter settle
#: leaves temperature an indication.
TEMPERATURE_SETTLE_SECONDS = 300.0
#: After a change, before measuring: a clock limit takes a moment to show.
SETTLE_SECONDS = 60.0
SAMPLE_SECONDS = 5.0
#: A running trial that has not said so for this long has no process behind it.
STALE_SECONDS = 45.0
SWEEP_SECONDS = 15.0
#: Finished trials kept: the newest, and nothing older than this.
KEEP_TRIALS = 100
KEEP_DAYS = 60
#: Said when the run has no benchmark to estimate from.
DEFAULT_MINUTES = 20
#: How many times the setting changes in A B B A B A A B after the warm-up's
#: own settle, and a settle follows each.
SETTLES = 6
#: What a leg's overhead is beyond the requests: tokenizer, connection, report.
LEG_OVERHEAD_SECONDS = 45.0

#: A short chat benchmark: one prompt size, one decode length, one user.
LEG_PARAMS: dict[str, Any] = {
    "pp": [2048],
    "tg": [128],
    "depth": [0],
    "concurrency": [1],
    "runs": 3,
}

#: Which process runs a trial, to tell a trial this process owns from one a
#: restart left behind.
PROCESS = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TrialRow(Base):
    """One trial; the whole record is in ``record``."""

    __tablename__ = "setting_trials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record: Mapped[dict] = mapped_column(JSON, default=dict)


class TrialKey(Base):
    """A node or a run that a live trial holds. The primary key is the guard:
    two trials cannot both insert it, whoever checked first."""

    __tablename__ = "setting_trial_keys"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    trial_id: Mapped[str] = mapped_column(String(64), index=True)


class TrialBusy(RuntimeError):
    """Another trial holds this node or this run."""


class TrialRefused(ValueError):
    """The trial cannot be started, in words that say why."""


class TrialChanged(RuntimeError):
    """A node's setting is not what the trial set, so it is not the trial's to change."""


# -- The settings it can try -------------------------------------------------


class Setting:
    """One thing on a node that can be read, changed and put back."""

    name = ""

    def read(self, node: Any) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def apply(self, node: Any, value: int) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def check(self, value: int) -> None:
        """Raise ``TrialRefused`` for a value this setting would not take."""

    def can_be_set(self, node: Any) -> str:
        """Why this node cannot be given the setting, empty when it can."""
        return ""


class GpuClockLimit(Setting):
    """A GB10's graphics clock limit through the node's helper.

    ``0`` is no limit. A limit set by hand cannot be read, so "as it was" is
    the limit this app holds: a hand-set one is cleared by the first leg that
    puts "no limit" back, and the page says so before it starts.
    """

    name = "gpu_clock_limit"

    def read(self, node: Any) -> int:
        from spark_pulse.agent import helper_pb2  # noqa: PLC0415

        return int(tools.helper.invoke(node, helper_pb2.GetGpuClockLimit()).limit_mhz)

    def apply(self, node: Any, value: int) -> None:
        from spark_pulse.agent import helper_pb2  # noqa: PLC0415

        tools.helper.invoke(node, helper_pb2.SetGpuClockLimit(max_mhz=value))

    def check(self, value: int) -> None:
        if value <= 0:
            raise TrialRefused("name the limit to try, in MHz")

    def can_be_set(self, node: Any) -> str:
        try:
            self.read(node)
        except Exception as exc:  # noqa: BLE001 - said to the person
            return f"its helper cannot be asked ({exc})"
        try:
            gpus = tools.node_stats.for_node(node).get("gpu") or []
        except Exception:  # noqa: BLE001 - unread, so the helper decides
            gpus = []
        names = [str(g.get("name", "")) for g in gpus]
        if names and not any("GB10" in name for name in names):
            return "its GPU is not a GB10"
        return ""


SETTINGS: dict[str, Setting] = {GpuClockLimit.name: GpuClockLimit()}


# -- Storage -----------------------------------------------------------------

#: Read-modify-writes of a record, in this process. The row lock
#: (``FOR UPDATE``, which PostgreSQL honours and SQLite does not need) is what
#: holds between processes.
_write_lock = threading.RLock()


def _get(trial_id: str) -> dict | None:
    with session_scope() as session:
        row = session.get(TrialRow, trial_id)
        return dict(row.record) if row is not None else None


def get_trial(trial_id: str) -> dict | None:
    return _get(trial_id)


def _release(session: Any, record: dict) -> None:
    """Free the node and run keys of an ended trial that owes nothing."""
    if record.get("status") in FINISHED and not record.get("restore_owed"):
        session.execute(delete(TrialKey).where(TrialKey.trial_id == record["id"]))


def _update(trial_id: str, **fields: Any) -> dict | None:
    """Change fields of one record, atomically; the stored record afterwards.

    A status change must be a move the table allows, and a field of a running
    trial is not written to an ended one. A write that the record's state does
    not allow is dropped and the record as it is comes back, so a caller that
    lost a race reads the answer instead of overwriting it.
    """
    with _write_lock, session_scope() as session:
        row = session.get(TrialRow, trial_id, with_for_update=True)
        if row is None:
            return None
        record = dict(row.record)
        status = record.get("status", RUNNING)
        wanted = fields.get("status")
        if (
            wanted is not None
            and wanted != status
            and wanted not in TRANSITIONS.get(status, frozenset())
        ):
            fields = {k: v for k, v in fields.items() if k != "status"}
        if status != RUNNING:
            fields = {k: v for k, v in fields.items() if k not in LIVE_FIELDS}
        if not fields:
            return record
        record.update(fields)
        row.record = record
        _release(session, record)
        return record


def _update_node(trial_id: str, node_id: str, **fields: Any) -> dict | None:
    """Change one node's entry in the record, leaving the others as stored."""
    with _write_lock, session_scope() as session:
        row = session.get(TrialRow, trial_id, with_for_update=True)
        if row is None:
            return None
        record = dict(row.record)
        record["nodes"] = [
            {**n, **fields} if n["node_id"] == node_id else n for n in record["nodes"]
        ]
        row.record = record
        return record


def list_trials(node_id: str = "") -> list[dict]:
    """Newest first, optionally of one node (any node of the run counts)."""
    with session_scope() as session:
        rows = [dict(r.record) for r in session.scalars(select(TrialRow))]
    if node_id:
        rows = [
            r for r in rows if node_id in [n["node_id"] for n in r.get("nodes", [])]
        ]
    return sorted(rows, key=lambda r: r.get("started_at", ""), reverse=True)


def active_trials() -> list[dict]:
    return [r for r in list_trials() if r.get("status") == RUNNING]


def prune() -> int:
    """Delete finished trials past the newest ``KEEP_TRIALS`` or ``KEEP_DAYS``
    old that owe no restore; the number deleted."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    finished = [
        r
        for r in list_trials()
        if r.get("status") in FINISHED and not r.get("restore_owed")
    ]
    stale = [
        r["id"]
        for i, r in enumerate(finished)
        if i >= KEEP_TRIALS or r.get("started_at", "") < cutoff
    ]
    if not stale:
        return 0
    with _write_lock, session_scope() as session:
        for trial_id in stale:
            row = session.get(TrialRow, trial_id)
            if row is not None:
                session.delete(row)
    return len(stale)


def _claim(trial_id: str, keys: list[str], record: dict) -> None:
    """Take the keys and write the record in one transaction: the primary key
    refuses a second holder, whoever looked first. Raises ``TrialBusy``."""
    try:
        with _write_lock, session_scope() as session:
            for key in keys:
                session.add(TrialKey(key=key, trial_id=trial_id))
            session.add(TrialRow(id=trial_id, record=dict(record)))
            session.flush()
    except IntegrityError as exc:
        raise TrialBusy(
            "another measurement already holds one of these nodes or this run; "
            "wait for it or cancel it"
        ) from exc


def _acquire(trial_id: str, keys: list[str]) -> None:
    """Take every key or none: the primary key refuses a second holder."""
    try:
        with session_scope() as session:
            for key in keys:
                session.add(TrialKey(key=key, trial_id=trial_id))
            session.flush()
    except IntegrityError as exc:
        raise TrialBusy(
            "another measurement already holds one of these nodes or this run; "
            "wait for it or cancel it"
        ) from exc


# -- Stopping ----------------------------------------------------------------


class _Stopped(Exception):
    """The trial was cancelled or ended between two steps."""


def _check(trial_id: str) -> None:
    """Raise when the trial is no longer running, on any replica."""
    record = _get(trial_id)
    if record is None or record.get("status") != RUNNING:
        raise _Stopped()


# One change of a node's setting at a time, whoever asks.
_apply_lock = threading.Lock()


# -- The measurement ---------------------------------------------------------


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _t_cdf5(t: float) -> float:
    """The Student t distribution with five degrees of freedom, in closed form."""
    theta = math.atan(t / math.sqrt(5.0))
    c = math.cos(theta)
    return 0.5 + (theta + math.sin(theta) * c * (1.0 + 2.0 * c * c / 3.0)) / math.pi


def t_critical(two_sided_alpha: float) -> float:
    """The t that a difference must pass at ``DF`` = 5 degrees of freedom."""
    target = 1.0 - two_sided_alpha / 2.0
    low, high = 0.0, 100.0
    for _ in range(80):
        mid = (low + high) / 2.0
        low, high = (mid, high) if _t_cdf5(mid) < target else (low, mid)
    return (low + high) / 2.0


def fit(values: list[float]) -> dict[str, float]:
    """B minus A, from the eight legs in their order, with a line for drift.

    Each leg is one reading (the mean of its requests: three requests of one
    leg are not three independent samples, so the leg is the unit). The model
    is ``value = level + effect * (B or A) + drift * time``. The order
    A B B A B A A B puts both conditions at the same mean time and makes the
    two terms uncorrelated, so ``effect`` is the plain difference of means and
    a steady drift cancels exactly. What is left over (eight legs, three
    terms) is five degrees of freedom to judge the noise by.
    """
    n = len(values)
    times = [i - (n - 1) / 2.0 for i in range(n)]
    sign = [0.5 if label == "B" else -0.5 for label in MEASURED]
    level = sum(values) / n
    effect = sum(v * c for v, c in zip(values, sign)) / sum(c * c for c in sign)
    drift = sum(v * t for v, t in zip(values, times)) / sum(t * t for t in times)
    rss = sum(
        (v - level - effect * c - drift * t) ** 2
        for v, c, t in zip(values, sign, times)
    )
    sigma = math.sqrt(rss / DF)
    return {
        "effect": effect,
        "sigma": sigma,
        "stderr": sigma * math.sqrt(1.0 / sum(c * c for c in sign)),
        "drift": drift,
    }


#: Which one metric each judged figure is, the share of the 5% it may spend
#: (speed alone decides faster or slower; the two beside it share the rest, so
#: the whole verdict wrongly calls a difference less than one time in twenty),
#: and the key a leg gives it under.
METRICS: tuple[tuple[str, str, float], ...] = (
    ("speed", "tokens_per_second", 0.02),
    ("temperature", "temperature_c", 0.01),
    ("power", "power_w", 0.01),
)
#: The smallest difference, in standard errors, that is found eight times in
#: ten at the speed's level (see ``tests/test_setting_trials_statistics.py``).
DETECT_FACTOR = 4.6


def _judge(values: list[float], alpha: float) -> dict[str, Any]:
    result = fit(values)
    mean = statistics.fmean(values)
    # A reading that is the same to the digit has no spread to judge by: a
    # tenth of a percent of the reading is the least noise a real one has.
    stderr = max(result["stderr"], abs(mean) * FLOOR / math.sqrt(2.0))
    half = t_critical(alpha) * stderr
    effect = result["effect"]
    level_a = statistics.fmean(
        [v for v, label in zip(values, MEASURED) if label == "A"]
    )
    level_b = statistics.fmean(
        [v for v, label in zip(values, MEASURED) if label == "B"]
    )
    return {
        "a": round(level_a, 2),
        "b": round(level_b, 2),
        "change": round(effect, 2),
        "percent": round(effect / level_a * 100, 1) if level_a else None,
        "spread": round(result["sigma"], 3),
        "interval": [round(effect - half, 2), round(effect + half, 2)],
        "measurable": abs(effect) > half,
        "detectable_percent": (
            round(DETECT_FACTOR * stderr / level_a * 100, 1) if level_a else None
        ),
    }


def verdict_of(legs: list[dict]) -> dict[str, Any]:
    """What the legs say, judged on the eight kept ones (A B B A B A A B).

    The warm-up and any leg that was voided are not in it. A figure that any of
    the eight is missing is left out, not filled in. Only decode speed decides
    whether the setting was faster, slower or made no measurable difference;
    temperature and power are given beside it, each judged at a smaller share
    of the 5% so that the three together keep to it.
    """
    kept = [
        leg for leg in legs if leg.get("label") in ("A", "B") and not leg.get("voided")
    ]
    if [leg["label"] for leg in kept] != list(MEASURED):
        return {
            "call": "unknown",
            "measurable": False,
            "metrics": {},
            "traffic_checked": False,
            "temperature_indicative": True,
        }
    metrics: dict[str, Any] = {}
    for name, key, alpha in METRICS:
        values = [leg.get(key) for leg in kept]
        if any(v is None for v in values):
            continue
        metrics[name] = _judge([float(v) for v in values if v is not None], alpha)
    speed = metrics.get("speed")
    call = "none"
    if speed is not None and speed["measurable"]:
        call = "faster" if speed["change"] > 0 else "slower"
    if speed is None:
        call = "unknown"
    return {
        "call": call,
        "measurable": call in ("faster", "slower"),
        "metrics": metrics,
        "traffic_checked": all(leg.get("traffic") == "quiet" for leg in kept),
        # The settle is a minute: a GPU takes minutes to reach its temperature.
        "temperature_indicative": SETTLE_SECONDS < TEMPERATURE_SETTLE_SECONDS,
    }


def _speed(results: dict) -> float | None:
    """Mean decode speed over the tests, ``None`` when nothing gave one."""
    values = [
        float(t["tg_tps"])
        for t in (results or {}).get("tests") or []
        if t.get("tg_tps") is not None and not t.get("prefill_phase")
    ]
    return _mean(values)


class _NodeSampler:
    """GPU temperature and power of every node of the run, while a leg runs.

    A light read (the agent is asked for the GPUs alone), through the agent.
    Power is summed over the nodes and temperature is the hottest node's,
    because a run is as hot as its hottest GPU and draws what all of them do.
    """

    def __init__(self, nodes: list[Any], trial_id: str) -> None:
        self.nodes = nodes
        self.trial_id = trial_id
        self.temperatures: list[list[float]] = [[] for _ in nodes]
        self.powers: list[list[float]] = [[] for _ in nodes]
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="setting-trial-sampler", daemon=True
        )

    def _read(self) -> None:
        for index, node in enumerate(self.nodes):
            try:
                service = tools.node_service.NodeServices()(node)
                stats = service.get_node_stats(include=("gpus",))
            except Exception as exc:  # noqa: BLE001 - a reading is never a failure
                logger.debug("trial sample skipped: %s", exc)
                continue
            for gpu in stats.gpus:
                if gpu.HasField("temperature_celsius"):
                    self.temperatures[index].append(float(gpu.temperature_celsius))
                if gpu.HasField("power_watts"):
                    self.powers[index].append(float(gpu.power_watts))

    def _run(self) -> None:
        while True:
            # A leg takes minutes: this is what says the trial is still alive.
            _update(self.trial_id, heartbeat_at=_now())
            self._read()
            if self._stop.wait(SAMPLE_SECONDS):
                return

    def __enter__(self) -> "_NodeSampler":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=15)

    def power(self) -> float | None:
        means = [m for m in (_mean(p) for p in self.powers) if m is not None]
        return sum(means) if means else None

    def temperature(self) -> float | None:
        means = [m for m in (_mean(t) for t in self.temperatures) if m is not None]
        return max(means) if means else None


def _traffic(deployment_id: str, began: float, ended: float) -> str:
    """``quiet``, ``busy`` or ``unchecked``: did anybody else use the engine?

    The benchmark sends one request at a time, so the engine's own request
    gauges say more than one running, or any waiting, only when somebody else
    is using it. They are sampled every few seconds, so a short request between
    two samples slips by (the spread still judges it). An engine that publishes
    no gauges is ``unchecked``, never ``quiet``.
    """
    try:
        window = tools.engine_metrics.snapshot(deployment_id)
    except Exception:  # noqa: BLE001 - no reading is not a quiet engine
        return "unchecked"
    if not window.get("available"):
        return "unchecked"
    inside = [
        r
        for r in window.get("samples") or []
        if began <= float(r.get("t") or 0.0) <= ended
    ]
    seen = [r for r in inside if r.get("running") is not None]
    if not seen:
        return "unchecked"
    if any((r["running"] or 0) > LEG_PARAMS["concurrency"][0] for r in seen) or any(
        (r.get("waiting") or 0) > 0 for r in inside
    ):
        return "busy"
    return "quiet"


def _measure(record: dict, nodes: list[Any], label: str, value: int | None) -> dict:
    """One benchmark of the run, with its nodes read beside it."""
    trial_id = record["id"]
    benchmark = tools.benchmarking.create_benchmark(
        deployment_id=record["deployment_id"],
        params=dict(LEG_PARAMS),
        recipe_id=str(record.get("recipe_id") or ""),
        recipe_name=str(record.get("recipe_name") or ""),
    )
    _update(trial_id, current_benchmark_id=benchmark["benchmark_id"])
    began = time.time()
    with _NodeSampler(nodes, trial_id) as sampler:
        tools.benchmarking.execute_benchmark(benchmark["benchmark_id"])
    ended = time.time()
    # A cancel ended the tool: that is a stop, not a failed leg.
    _check(trial_id)
    finished = tools.benchmarking.get_benchmark(benchmark["benchmark_id"]) or {}
    leg: dict[str, Any] = {
        "label": label,
        "value": value,
        "benchmark_id": benchmark["benchmark_id"],
        "status": finished.get("status", ""),
        "tokens_per_second": None,
        "temperature_c": None,
        "power_w": None,
        "traffic": _traffic(record["deployment_id"], began, ended),
        "voided": False,
    }
    # Somebody else's requests share the engine: the leg is not a measurement
    # of the setting. It is kept (it is a benchmark) but not counted.
    leg["voided"] = leg["traffic"] == "busy"
    if finished.get("status") != "completed":
        error = (finished.get("results") or {}).get(
            "error"
        ) or "the benchmark did not finish"
        raise RuntimeError(f"leg {label} failed: {error}")
    speed = _speed(finished.get("results") or {})
    leg["tokens_per_second"] = round(speed, 2) if speed is not None else None
    temperature, power = sampler.temperature(), sampler.power()
    leg["temperature_c"] = round(temperature, 1) if temperature is not None else None
    leg["power_w"] = round(power, 1) if power is not None else None
    return leg


# -- Changing and restoring the setting -----------------------------------------


def _node_of(entry: dict) -> Any:
    node = tools.node_registry.get_node(entry["node_id"])
    if node is None:
        raise RuntimeError(f"{entry.get('name') or entry['node_id']} is gone")
    return node


def _set_everywhere(record: dict, value: int) -> None:
    """Give every node of the run ``value``, one at a time. A failure stops it
    at that node; what was changed is recorded and is put back by the caller."""
    setting = SETTINGS[record["setting"]]
    for entry in record["nodes"]:
        node = _node_of(entry)
        with _apply_lock:
            # Cancelled between the last check and here: nothing may change after
            # the cancel has put things back.
            _check(record["id"])
            # Recorded before the change: if it half-lands, a restore reads the
            # node and decides, instead of trusting that nothing happened.
            _update_node(record["id"], entry["node_id"], applied=value)
            setting.apply(node, value)


def _settle(trial_id: str) -> dict | None:
    """Try every node still owed its setting back; the record afterwards.

    Each node is read first: it is put back only if it still holds what the
    trial set. A node that holds the original already needs nothing; one that
    holds anything else was changed by somebody since, and is left as it is
    with a note saying so. A node that cannot be reached stays owed, for the
    leader loop to try again.
    """
    record = _get(trial_id)
    if record is None or not record.get("restore_owed"):
        return record
    setting = SETTINGS[record["setting"]]
    owed = list(record["restore_owed"])
    notes = list(record.get("notes") or [])
    for entry in record["nodes"]:
        if entry["node_id"] not in owed:
            continue
        name = entry.get("name") or entry["node_id"]
        try:
            node = _node_of(entry)
            with _apply_lock:
                current = setting.read(node)
                if current == entry["original"]:
                    pass
                elif entry.get("applied") is not None and current == entry["applied"]:
                    setting.apply(node, int(entry["original"]))
                else:
                    notes.append(
                        f"{name} now holds {current}, not the {entry.get('applied')} this "
                        f"measurement set, so it was left as it is"
                    )
        except Exception as exc:  # noqa: BLE001 - owed: tried again by the loop
            logger.info("restoring %s is still owed: %s", name, exc)
            continue
        owed.remove(entry["node_id"])
    with _write_lock, session_scope() as session:
        row = session.get(TrialRow, trial_id, with_for_update=True)
        if row is None:
            return None
        current_record = dict(row.record)
        current_record["restore_owed"] = [
            n for n in current_record.get("restore_owed", []) if n in owed
        ]
        current_record["notes"] = notes
        current_record["restored"] = not current_record["restore_owed"]
        row.record = current_record
        _release(session, current_record)
        return current_record


def _end(
    trial_id: str, status: str, message: str, *, restore: bool, **extra: Any
) -> None:
    """End the trial and, when asked, owe every changed node its setting back."""
    record = _get(trial_id)
    if record is None or record.get("status") != RUNNING:
        return
    owed = (
        [n["node_id"] for n in record["nodes"] if n.get("applied") is not None]
        if restore
        else []
    )
    after = _update(
        trial_id,
        status=status,
        message=message,
        restore_owed=owed,
        restored=restore and not owed,
        finished_at=_now(),
        **extra,
    )
    if after is not None and after.get("status") == status and owed:
        _settle(trial_id)


def _wait(trial_id: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check(trial_id)
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    _update(trial_id, heartbeat_at=_now())


def _run(trial_id: str) -> None:
    """The trial's thread: a warm-up, A B B A B A A B, then the verdict.

    A leg other traffic spoiled is run once more; a second one ends the trial
    with "too much other traffic to tell", still at the tried value so keep and
    undo mean what they say.
    """
    record = _get(trial_id)
    if record is None:
        return
    try:
        nodes = [_node_of(entry) for entry in record["nodes"]]
        legs: list[dict] = []
        condition = ""
        for index, label in enumerate(PLAN):
            wanted = "B" if label == "B" else "A"
            for attempt in (1, 2):
                _check(trial_id)
                if wanted != condition:
                    if wanted == "B":
                        _set_everywhere(record, int(record["value"]))
                    else:
                        # A is each node as it was: not one number for all of them.
                        _restore_to_original(record)
                    condition = wanted
                    _update(trial_id, step=index, heartbeat_at=_now(), legs=legs)
                    _wait(trial_id, SETTLE_SECONDS)
                _update(trial_id, step=index, heartbeat_at=_now())
                value = int(record["value"]) if wanted == "B" else None
                leg = _measure(record, nodes, label, value)
                legs.append(leg)
                _update(trial_id, legs=list(legs), heartbeat_at=_now())
                if not leg["voided"]:
                    break
            else:
                if condition != "B":
                    _set_everywhere(record, int(record["value"]))
                _end(
                    trial_id,
                    COMPLETED,
                    "too much other traffic to tell",
                    restore=False,
                    verdict={
                        "call": "traffic",
                        "measurable": False,
                        "metrics": {},
                        "traffic_checked": True,
                        "temperature_indicative": True,
                    },
                )
                return
            _update(trial_id, step=index + 1)
        verdict = verdict_of(legs)
        # The setting is left at B: the person keeps it or undoes it.
        _end(trial_id, COMPLETED, "", restore=False, verdict=verdict)
    except _Stopped:
        _end(trial_id, CANCELLED, "cancelled", restore=True)
    except Exception as exc:  # noqa: BLE001 - whatever it was, the setting goes back
        logger.warning("trial %s failed: %s", trial_id, exc)
        _end(trial_id, ERROR, str(exc), restore=True)


def _restore_to_original(record: dict) -> None:
    """Condition A: every node as it was, through the same read-first rule."""
    setting = SETTINGS[record["setting"]]
    for entry in record["nodes"]:
        node = _node_of(entry)
        with _apply_lock:
            _check(record["id"])
            current = setting.read(node)
            if current != entry["original"]:
                _update_node(
                    record["id"], entry["node_id"], applied=int(entry["original"])
                )
                setting.apply(node, int(entry["original"]))


# -- The entry points ----------------------------------------------------------


def estimate_minutes(run: dict) -> int:
    """How long a trial of this run takes, from the run's own measured speed.

    Four legs, each a settle, the benchmark's requests at the speed the run
    last measured (prefill and decode) and a fixed overhead. A run never
    measured gets ``DEFAULT_MINUTES``.
    """
    try:
        history = tools.benchmarking.list_benchmarks()
    except Exception:  # noqa: BLE001 - no history is not a failure
        history = []
    for record in history:
        if record.get("deployment_id") != run.get("deployment_id"):
            continue
        if record.get("status") != "completed":
            continue
        tests = [t for t in (record.get("results") or {}).get("tests") or []]
        decode = [t["tg_tps"] for t in tests if t.get("tg_tps")]
        prefill = [t["pp_tps"] for t in tests if t.get("pp_tps")]
        if not decode:
            continue
        seconds = LEG_PARAMS["runs"] * (
            LEG_PARAMS["tg"][0] / statistics.fmean(decode)
            + (LEG_PARAMS["pp"][0] / statistics.fmean(prefill) if prefill else 0.0)
        )
        total = len(PLAN) * (LEG_OVERHEAD_SECONDS + seconds) + SETTLES * SETTLE_SECONDS
        return max(1, math.ceil(total / 60))
    return DEFAULT_MINUTES


def _nodes_of_run(run: dict) -> list[Any]:
    """The registry's nodes a run uses, in the run's order; ``[]`` if one is unknown."""
    found = []
    by_address = {n.address: n for n in tools.node_registry.list_nodes()}
    for address in run.get("nodes") or []:
        node = by_address.get(address)
        if node is None:
            return []
        found.append(node)
    return found


def eligible_runs(node: Any) -> list[dict]:
    """The runs on ``node`` that are serving and that a trial can measure."""
    runs = []
    for run in tools.deploy_dispatch.list_deployments() or []:
        if not isinstance(run, dict) or not _serves_on(run, node):
            continue
        deployment_id = run.get("deployment_id") or run.get("id")
        if not deployment_id:
            continue
        runs.append(
            {
                "deployment_id": deployment_id,
                "name": run.get("name") or "",
                "recipe_id": run.get("recipe_id") or "",
                "nodes": [n.name for n in _nodes_of_run(run)],
                "minutes": estimate_minutes({**run, "deployment_id": deployment_id}),
            }
        )
    return runs


def _serves_on(run: dict, node: Any) -> bool:
    if tools.run_state.phase_of(run) != tools.run_state.RUNNING:
        return False
    if tools.recipe_schema.serves_of(run) != tools.recipe_schema.DEFAULT_SERVES:
        return False
    return node.address in (run.get("nodes") or [])


def start(
    node_id: str, deployment_id: str, value: int, setting: str = GpuClockLimit.name
) -> dict:
    """Begin a trial in its own thread. Raises ``TrialRefused`` or ``TrialBusy``."""
    chosen = SETTINGS.get(setting)
    if chosen is None:
        raise TrialRefused(f"no such setting: {setting}")
    chosen.check(value)
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise TrialRefused(f"no such node: {node_id}")
    run = tools.deploy_dispatch.get_deployment(deployment_id)
    if not isinstance(run, dict):
        raise TrialRefused(f"no such run: {deployment_id}")
    if not _serves_on(run, node):
        raise TrialRefused(
            f"{run.get('name') or deployment_id} is not a chat run serving on "
            f"{node.name}: measure a run that is already serving there"
        )
    nodes = _nodes_of_run(run)
    if not nodes:
        raise TrialRefused(
            f"{run.get('name') or deployment_id} runs on a node this control plane does "
            "not know, so its setting cannot be changed and put back"
        )
    entries = []
    for each in nodes:
        # All or nothing: one node that cannot be limited refuses the whole run.
        why = chosen.can_be_set(each)
        if why:
            raise TrialRefused(f"{each.name} cannot be measured: {why}")
        try:
            original = chosen.read(each)
        except Exception as exc:  # noqa: BLE001 - no reading, no change
            raise TrialRefused(
                f"{each.name}'s setting could not be read first: {exc}"
            ) from exc
        entries.append(
            {
                "node_id": each.id,
                "name": each.name,
                "address": each.address,
                "original": original,
                "applied": None,
            }
        )
    if all(e["original"] == value for e in entries):
        raise TrialRefused(
            "the nodes already have that value, so there is nothing to compare"
        )
    trial_id = str(uuid.uuid4())
    record = {
        "id": trial_id,
        "status": RUNNING,
        "setting": setting,
        "node_id": node_id,
        "nodes": entries,
        "deployment_id": deployment_id,
        "recipe_id": str(run.get("recipe_id") or ""),
        "recipe_name": str(run.get("name") or ""),
        "value": value,
        "plan": list(PLAN),
        "step": 0,
        "legs": [],
        "verdict": None,
        "message": "",
        "notes": [],
        "restored": False,
        "restore_owed": [],
        "kept": False,
        "undone": False,
        "process": PROCESS,
        "started_at": _now(),
        "heartbeat_at": _now(),
        "finished_at": "",
    }
    keys = [f"node:{e['node_id']}" for e in entries] + [f"run:{deployment_id}"]
    _claim(trial_id, keys, record)
    threading.Thread(
        target=_run, args=(trial_id,), name="setting-trial", daemon=True
    ).start()
    return record


def cancel(trial_id: str) -> dict | None:
    """Stop a trial now: end the leg in flight and put the setting back.

    Works from any replica: it ends the record, which the process running the
    trial reads between steps, and asks the benchmark to stop, which that
    process's tool reads between polls.
    """
    record = _get(trial_id)
    if record is None or record.get("status") != RUNNING:
        return record
    _end(trial_id, CANCELLED, "cancelled", restore=True)
    benchmark_id = (_get(trial_id) or {}).get("current_benchmark_id") or ""
    if benchmark_id:
        try:
            tools.benchmarking.cancel_benchmark(benchmark_id)
        except Exception:  # noqa: BLE001 - the record is ended either way
            logger.exception("could not ask benchmark %s to stop", benchmark_id)
    return _get(trial_id)


def undo(trial_id: str) -> dict | None:
    """After a completed trial: put the nodes back as they were, where they still
    hold what the trial set. A node that moved since is left, and said so."""
    record = _get(trial_id)
    if (
        record is None
        or record.get("status") != COMPLETED
        or record.get("undone")
        or record.get("kept")
    ):
        return record
    owed = [n["node_id"] for n in record["nodes"] if n.get("applied") is not None]
    _update_final(trial_id, undone=True, restore_owed=owed, restored=not owed)
    return _settle(trial_id)


def keep(trial_id: str) -> dict | None:
    """After a completed trial: say, on the server, that the tried value stays."""
    record = _get(trial_id)
    if record is None or record.get("status") != COMPLETED or record.get("undone"):
        return record
    return _update_final(trial_id, kept=True)


def _update_final(trial_id: str, **fields: Any) -> dict | None:
    """Change fields of an ended record (the person's choice, a restore owed)."""
    with _write_lock, session_scope() as session:
        row = session.get(TrialRow, trial_id, with_for_update=True)
        if row is None:
            return None
        record = {**row.record, **fields}
        row.record = record
        _release(session, record)
        return record


def recover() -> int:
    """Put back what a stopped control plane left changed, and retry what is owed.

    A running trial of this process is left alone. Another process's is ended
    once it has been silent for ``STALE_SECONDS`` (a restart of the control
    plane midway), and its nodes are owed their setting back. Any trial, ended
    or not, that still owes a node is tried again; the count is the trials
    this pass ended or settled.
    """
    handled = 0
    now = datetime.now(timezone.utc)
    for record in list_trials():
        if record.get("status") == RUNNING:
            if record.get("process") == PROCESS:
                continue
            try:
                beat = datetime.fromisoformat(record.get("heartbeat_at") or "")
            except ValueError:
                beat = datetime.fromtimestamp(0, timezone.utc)
            if (now - beat).total_seconds() < STALE_SECONDS:
                continue
            _end(
                record["id"],
                INTERRUPTED,
                "the control plane stopped while it measured",
                restore=True,
            )
            handled += 1
        elif record.get("restore_owed"):
            _settle(record["id"])
            handled += 1
    if handled:
        logger.warning(
            "Settled %d setting trial(s) a restart or an outage left", handled
        )
    prune()
    return handled


_sweeper_stop: threading.Event | None = None
_sweeper_thread: threading.Thread | None = None
_sweeper_lock = threading.Lock()


def _sweep_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            recover()
        except Exception:  # noqa: BLE001 - the next pass tries again
            logger.exception("trial recovery failed")
        stop.wait(SWEEP_SECONDS)


def start_sweeper() -> None:
    """Leader loop: put back what a stopped control plane left changed."""
    global _sweeper_stop, _sweeper_thread
    with _sweeper_lock:
        if _sweeper_thread is not None and _sweeper_thread.is_alive():
            return
        _sweeper_stop = threading.Event()
        _sweeper_thread = threading.Thread(
            target=_sweep_loop,
            args=(_sweeper_stop,),
            name="setting-trial-sweeper",
            daemon=True,
        )
        _sweeper_thread.start()


def stop_sweeper() -> None:
    global _sweeper_stop, _sweeper_thread
    with _sweeper_lock:
        stop, thread = _sweeper_stop, _sweeper_thread
        _sweeper_stop = _sweeper_thread = None
    if stop is not None:
        stop.set()
    if thread is not None:
        thread.join(timeout=5)
