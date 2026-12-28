"""Measuring a node setting before and after, on a run that already serves.

The person picks a run that is serving and a setting (today: a GB10's graphics
clock limit). The measurement starts nothing: it benchmarks that run four
times, A B A B, where A is the setting as it was and B the one being tried, and
says in one sentence what changed in speed, temperature and power, or that
nothing measurable did. Real users of that run feel it: the benchmark's
requests share its engine and the clock changes underneath it. The page says so
before the click.

Four rules hold it together.

* **The setting goes back.** Whatever ends a trial before it completes (a
  cancel, a failure, a restart of the control plane) puts the setting back to
  the value it had when the trial began. The original is written into the
  record before anything is changed, so a restart can find it.
  :func:`recover` does that for a record whose owner is gone, from the leader
  loop and so within a minute of a restart.
* **A completed trial leaves the setting as B** and asks: keep it, or undo
  (:func:`undo`), which is the same put-back.
* **A difference inside the spread is no difference.** Each condition has two
  readings; if the means differ by less than the larger of the two ranges (or
  1% of the reading, for two that agree by luck), the answer is "no measurable
  difference", never a percentage that is noise.
* **Unknown is not zero.** A figure the node did not report is absent from the
  verdict, not 0.

The benchmark is the ordinary one (``tools.benchmarking``) so each leg is on the
Benchmarks page and the four can be put side by side on the compare page. What
a leg is measured against is read from the node while it runs: the setting's
own reading, the GPU's temperature and its power draw.
"""

from __future__ import annotations

import logging
import os
import statistics
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, String, select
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
#: A trial that no longer changes anything.
FINISHED = frozenset({COMPLETED, CANCELLED, ERROR, INTERRUPTED})

#: What each leg is: A the setting as it was, B the one tried.
PLAN = ("A", "B", "A", "B")
#: Said on the button, before the click.
TRIAL_MINUTES = 12
#: After a change, before measuring: a clock limit takes a moment to show.
SETTLE_SECONDS = 30.0
SAMPLE_SECONDS = 5.0
#: The least a difference must be, as a share of the reading, to count.
NOISE_FLOOR = 0.01
#: A running trial that has not said so for this long has no process behind it.
STALE_SECONDS = 45.0
SWEEP_SECONDS = 15.0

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


class TrialBusy(RuntimeError):
    """Another trial is measuring this node or this run."""


class TrialRefused(ValueError):
    """The trial cannot be started, in words that say why."""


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


SETTINGS: dict[str, Setting] = {GpuClockLimit.name: GpuClockLimit()}


# -- Storage -----------------------------------------------------------------


def _get(trial_id: str) -> dict | None:
    with session_scope() as session:
        row = session.get(TrialRow, trial_id)
        return dict(row.record) if row is not None else None


def _put(record: dict) -> None:
    with session_scope() as session:
        row = session.get(TrialRow, record["id"])
        if row is None:
            session.add(TrialRow(id=record["id"], record=dict(record)))
        else:
            row.record = dict(record)


def _update(trial_id: str, **fields: Any) -> dict | None:
    """Field-level update of the stored record; ``None`` when it is gone."""
    with session_scope() as session:
        row = session.get(TrialRow, trial_id)
        if row is None:
            return None
        record = dict(row.record)
        record.update(fields)
        row.record = record
        return record


def get_trial(trial_id: str) -> dict | None:
    return _get(trial_id)


def list_trials(node_id: str = "") -> list[dict]:
    """Newest first, optionally of one node."""
    with session_scope() as session:
        rows = [dict(r.record) for r in session.scalars(select(TrialRow))]
    rows = [r for r in rows if not node_id or r.get("node_id") == node_id]
    return sorted(rows, key=lambda r: r.get("started_at", ""), reverse=True)


def active_trials() -> list[dict]:
    return [r for r in list_trials() if r.get("status") == RUNNING]


# -- Cancelling --------------------------------------------------------------

_cancelled: set[str] = set()
_cancel_lock = threading.Lock()
#: One change of a node's setting at a time, whoever asks.
_apply_lock = threading.Lock()


def _is_cancelled(trial_id: str) -> bool:
    with _cancel_lock:
        return trial_id in _cancelled


class _Stopped(Exception):
    """The trial was cancelled between two steps."""


def _check(trial_id: str) -> None:
    if _is_cancelled(trial_id):
        raise _Stopped()


# -- The measurement ---------------------------------------------------------


def _mean(values: list[float]) -> float | None:
    return statistics.fmean(values) if values else None


def _spread(values: list[float]) -> float:
    return (max(values) - min(values)) if len(values) > 1 else 0.0


def _metric(a: list[float], b: list[float]) -> dict[str, Any] | None:
    """One figure under A and under B, and whether they differ beyond noise."""
    if not a or not b:
        return None
    mean_a, mean_b = statistics.fmean(a), statistics.fmean(b)
    # Two readings per condition can agree by luck: a difference under 1% of
    # the reading is never called a difference.
    spread = max(_spread(a), _spread(b), abs(mean_a) * NOISE_FLOOR)
    difference = mean_b - mean_a
    return {
        "a": round(mean_a, 2),
        "b": round(mean_b, 2),
        "change": round(difference, 2),
        "percent": round(difference / mean_a * 100, 1) if mean_a else None,
        "spread": round(spread, 2),
        "measurable": abs(difference) > spread,
    }


def verdict_of(legs: list[dict]) -> dict[str, Any]:
    """What the legs say: speed, temperature, power, and whether any differs.

    Only legs that were measured count, and a figure a leg did not give is left
    out of its metric. ``measurable`` is false when every metric that could be
    judged differs by less than its spread.
    """

    def series(label: str, key: str) -> list[float]:
        return [
            float(leg[key])
            for leg in legs
            if leg.get("label") == label and leg.get(key) is not None
        ]

    metrics = {
        name: _metric(series("A", key), series("B", key))
        for name, key in (
            ("speed", "tokens_per_second"),
            ("temperature", "temperature_c"),
            ("power", "power_w"),
        )
    }
    judged = {k: v for k, v in metrics.items() if v is not None}
    return {
        "metrics": judged,
        "measurable": any(m["measurable"] for m in judged.values()),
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
    """GPU temperature and power drawn while a leg runs, read through the agent."""

    def __init__(self, node: Any, trial_id: str) -> None:
        self.node = node
        self.trial_id = trial_id
        self.temperatures: list[float] = []
        self.powers: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="setting-trial-sampler", daemon=True
        )

    def _read(self) -> None:
        try:
            block = tools.node_stats.for_node(self.node)
        except Exception as exc:  # noqa: BLE001 - a reading is never a failure
            logger.debug("trial sample skipped: %s", exc)
            return
        for gpu in block.get("gpu") or []:
            if gpu.get("temperature") is not None:
                self.temperatures.append(float(gpu["temperature"]))
            if gpu.get("power_draw") is not None:
                self.powers.append(float(gpu["power_draw"]))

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


def _measure(record: dict, node: Any, label: str, value: int) -> dict:
    """One benchmark of the run, with the node read beside it."""
    deployment_id = record["deployment_id"]
    benchmark = tools.benchmarking.create_benchmark(
        deployment_id=deployment_id,
        params=dict(LEG_PARAMS),
        recipe_id=str(record.get("recipe_id") or ""),
        recipe_name=str(record.get("recipe_name") or ""),
    )
    with _NodeSampler(node, record["id"]) as sampler:
        tools.benchmarking.execute_benchmark(benchmark["benchmark_id"])
    finished = tools.benchmarking.get_benchmark(benchmark["benchmark_id"]) or {}
    leg: dict[str, Any] = {
        "label": label,
        "value": value,
        "benchmark_id": benchmark["benchmark_id"],
        "status": finished.get("status", ""),
        "tokens_per_second": None,
        "temperature_c": None,
        "power_w": None,
    }
    if finished.get("status") != "completed":
        error = (finished.get("results") or {}).get(
            "error"
        ) or "the benchmark did not finish"
        raise RuntimeError(f"leg {label} failed: {error}")
    speed = _speed(finished.get("results") or {})
    leg["tokens_per_second"] = round(speed, 2) if speed is not None else None
    temperature, power = _mean(sampler.temperatures), _mean(sampler.powers)
    leg["temperature_c"] = round(temperature, 1) if temperature is not None else None
    leg["power_w"] = round(power, 1) if power is not None else None
    return leg


def _change(record: dict, node: Any, value: int, *, guard: bool = True) -> None:
    """Put the setting at ``value``, one change at a time.

    A trial that was cancelled between its last check and here must not change
    anything after the cancel has put the setting back, so the check is made
    again under the lock.
    """
    with _apply_lock:
        if guard and _is_cancelled(record["id"]):
            raise _Stopped()
        SETTINGS[record["setting"]].apply(node, value)


def _restore(record: dict) -> str:
    """Put the setting back as the trial found it; the words for the record."""
    try:
        node = tools.node_registry.get_node(record["node_id"])
        if node is None:
            return "the node is gone, so the setting could not be put back"
        _change(record, node, int(record["original"]), guard=False)
    except Exception as exc:  # noqa: BLE001 - said on the record, never raised
        return f"the setting could not be put back: {exc}"
    return ""


def _wait(trial_id: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _check(trial_id)
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    _update(trial_id, heartbeat_at=_now())


def _finish(trial_id: str, status: str, message: str, restore: bool) -> None:
    """End the trial, putting the setting back first when asked."""
    record = _get(trial_id)
    if record is None or record.get("status") != RUNNING:
        return
    problem = _restore(record) if restore else ""
    _update(
        trial_id,
        status=status,
        message=(message + ("; " if message and problem else "") + problem).strip(),
        restored=restore and not problem,
        finished_at=_now(),
    )


def _run(trial_id: str) -> None:
    """The trial's thread: A B A B, then the verdict."""
    record = _get(trial_id)
    if record is None:
        return
    try:
        node = tools.node_registry.get_node(record["node_id"])
        if node is None:
            raise RuntimeError("the node is gone")
        legs: list[dict] = []
        for index, label in enumerate(PLAN):
            _check(trial_id)
            value = int(record["original"] if label == "A" else record["value"])
            _update(trial_id, step=index, heartbeat_at=_now(), legs=legs)
            _change(record, node, value)
            _wait(trial_id, SETTLE_SECONDS)
            legs.append(_measure(record, node, label, value))
            _update(trial_id, legs=list(legs), step=index + 1, heartbeat_at=_now())
        verdict = verdict_of(legs)
        # The setting is left at B: the person keeps it or undoes it.
        _update(trial_id, verdict=verdict)
        _finish(trial_id, COMPLETED, "", restore=False)
    except _Stopped:
        _finish(trial_id, CANCELLED, "cancelled", restore=True)
    except Exception as exc:  # noqa: BLE001 - whatever it was, the setting goes back
        logger.warning("trial %s failed: %s", trial_id, exc)
        _finish(trial_id, ERROR, str(exc), restore=True)
    finally:
        with _cancel_lock:
            _cancelled.discard(trial_id)


# -- The entry points ----------------------------------------------------------


def _node_of(node_id: str) -> Any:
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise TrialRefused(f"no such node: {node_id}")
    return node


def eligible_runs(node: Any) -> list[dict]:
    """The runs on ``node`` that are serving and that a trial can measure."""
    runs = []
    for run in tools.deploy_dispatch.list_deployments() or []:
        if not isinstance(run, dict) or not _serves_on(run, node):
            continue
        runs.append(
            {
                "deployment_id": run.get("deployment_id") or run.get("id"),
                "name": run.get("name") or "",
                "recipe_id": run.get("recipe_id") or "",
            }
        )
    return [r for r in runs if r["deployment_id"]]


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
    node = _node_of(node_id)
    run = tools.deploy_dispatch.get_deployment(deployment_id)
    if not isinstance(run, dict):
        raise TrialRefused(f"no such run: {deployment_id}")
    if not _serves_on(run, node):
        raise TrialRefused(
            f"{run.get('name') or deployment_id} is not a chat run serving on "
            f"{node.name}: measure a run that is already serving there"
        )
    for other in active_trials():
        if (
            other.get("node_id") == node_id
            or other.get("deployment_id") == deployment_id
        ):
            raise TrialBusy(
                f"trial {other['id']} is already measuring "
                f"{other.get('node_name') or other.get('node_id')}; wait for it or cancel it"
            )
    try:
        original = chosen.read(node)
    except Exception as exc:  # noqa: BLE001 - no reading, no change
        raise TrialRefused(f"the setting could not be read first: {exc}") from exc
    if original == value:
        raise TrialRefused(
            "the node already has that value, so there is nothing to compare"
        )
    record = {
        "id": str(uuid.uuid4()),
        "status": RUNNING,
        "setting": setting,
        "node_id": node_id,
        "node_name": node.name,
        "deployment_id": deployment_id,
        "recipe_id": str(run.get("recipe_id") or ""),
        "recipe_name": str(run.get("name") or ""),
        "original": original,
        "value": value,
        "plan": list(PLAN),
        "step": 0,
        "legs": [],
        "verdict": None,
        "message": "",
        "restored": False,
        "process": PROCESS,
        "started_at": _now(),
        "heartbeat_at": _now(),
        "finished_at": "",
    }
    _put(record)
    threading.Thread(
        target=_run, args=(record["id"],), name="setting-trial", daemon=True
    ).start()
    return record


def cancel(trial_id: str) -> dict | None:
    """Stop a trial and put the setting back now, without waiting for its leg."""
    record = _get(trial_id)
    if record is None or record.get("status") != RUNNING:
        return record
    with _cancel_lock:
        _cancelled.add(trial_id)
    _finish(trial_id, CANCELLED, "cancelled", restore=True)
    return _get(trial_id)


def undo(trial_id: str) -> dict | None:
    """After a completed trial: put the setting back as it was."""
    record = _get(trial_id)
    if record is None or record.get("status") != COMPLETED or record.get("undone"):
        return record
    problem = _restore(record)
    if problem:
        raise RuntimeError(problem)
    return _update(trial_id, undone=True, restored=True)


def recover() -> int:
    """Put back the setting of every trial whose process is gone; the count.

    A running trial of this process is left alone. Another process's is
    recovered once it has been silent for ``STALE_SECONDS``, which is how a
    restart of the control plane midway ends: the setting returns within a
    minute and the record says it was interrupted.
    """
    recovered = 0
    now = datetime.now(timezone.utc)
    for record in active_trials():
        if record.get("process") == PROCESS:
            continue
        try:
            beat = datetime.fromisoformat(record.get("heartbeat_at") or "")
        except ValueError:
            beat = datetime.fromtimestamp(0, timezone.utc)
        if (now - beat).total_seconds() < STALE_SECONDS:
            continue
        _finish(
            record["id"],
            INTERRUPTED,
            "the control plane stopped while it measured",
            restore=True,
        )
        recovered += 1
    if recovered:
        logger.warning("Recovered %d interrupted setting trial(s)", recovered)
    return recovered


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
