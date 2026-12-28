"""Measuring a node setting before and after, on a run that already serves."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from spark_pulse.tools import setting_trials as trials


def _leg(label, speed, temp, power):
    return {
        "label": label,
        "tokens_per_second": speed,
        "temperature_c": temp,
        "power_w": power,
    }


def test_a_difference_inside_the_spread_is_no_difference():
    legs = [
        _leg("A", 30.0, 60.0, 80.0),
        _leg("B", 29.0, 48.0, 51.0),
        _leg("A", 31.0, 61.0, 82.0),
        _leg("B", 30.5, 47.0, 50.0),
    ]
    metrics = trials.verdict_of(legs)["metrics"]
    # Speed: 30.5 against 29.75, and the legs themselves differ by 1 and 1.5.
    assert metrics["speed"]["measurable"] is False
    assert (
        metrics["temperature"]["measurable"] is True
        and metrics["temperature"]["change"] < -10
    )
    assert metrics["power"]["measurable"] is True and metrics["power"]["percent"] < -30
    assert trials.verdict_of(legs)["measurable"] is True


def test_nothing_measurable_says_so_and_an_unread_figure_is_absent_not_zero():
    legs = [_leg("A", 30.0, None, None), _leg("B", 30.2, None, None)] * 2
    verdict = trials.verdict_of(legs)
    assert verdict["measurable"] is False
    assert set(verdict["metrics"]) == {"speed"}


class World:
    """The control plane's neighbours, as the trial reaches them."""

    def __init__(self):
        self.limit = 0
        self.changes: list[int] = []
        self.fail_leg = None
        self.legs_run = 0
        self.block = threading.Event()
        self.block.set()
        self.node = SimpleNamespace(id="n1", name="spark-01", address="10.0.0.1")
        run = {
            "deployment_id": "d1",
            "name": "Qwen",
            "recipe_id": "qwen",
            "status": "running",
            "nodes": ["10.0.0.1"],
        }
        self.runs = {"d1": run}
        self.benchmarks: dict[str, dict] = {}

        helper = SimpleNamespace(
            invoke=self._invoke,
        )
        self.tools = SimpleNamespace(
            helper=helper,
            node_registry=SimpleNamespace(
                get_node=lambda i: self.node if i == "n1" else None
            ),
            deploy_dispatch=SimpleNamespace(
                get_deployment=lambda i: self.runs.get(i),
                list_deployments=lambda: list(self.runs.values()),
            ),
            run_state=SimpleNamespace(
                RUNNING="running",
                phase_of=lambda r: r["status"],
            ),
            recipe_schema=SimpleNamespace(
                DEFAULT_SERVES="chat", serves_of=lambda r: r.get("serves", "chat")
            ),
            benchmarking=SimpleNamespace(
                create_benchmark=self._create,
                execute_benchmark=self._execute,
                get_benchmark=lambda i: self.benchmarks.get(i),
            ),
            node_stats=SimpleNamespace(for_node=self._stats),
        )

    def _invoke(self, node, request, **_):
        name = type(request).DESCRIPTOR.name
        if name == "GetGpuClockLimit":
            return SimpleNamespace(limit_mhz=self.limit)
        self.limit = request.max_mhz
        self.changes.append(self.limit)
        return SimpleNamespace(limit_mhz=self.limit)

    def _stats(self, node):
        held = 1 if self.limit else 0
        return {"gpu": [{"temperature": 60 - 12 * held, "power_draw": 80 - 30 * held}]}

    def _create(self, **kw):
        bid = f"b{len(self.benchmarks)}"
        self.benchmarks[bid] = {"benchmark_id": bid, "status": "running", **kw}
        return self.benchmarks[bid]

    def _execute(self, bid):
        self.block.wait(5)
        self.legs_run += 1
        record = self.benchmarks[bid]
        if self.fail_leg == self.legs_run:
            record.update(status="error", results={"error": "the engine refused"})
            return
        speed = [30.4, 29.2, 29.6, 30.0][(self.legs_run - 1) % 4]
        record.update(status="completed", results={"tests": [{"tg_tps": speed}]})


@pytest.fixture
def world(monkeypatch):
    w = World()
    monkeypatch.setattr(trials, "tools", w.tools)
    monkeypatch.setattr(trials, "SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(trials, "SAMPLE_SECONDS", 0.05)
    trials._cancelled.clear()
    return w


def _until_done(trial_id, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        record = trials.get_trial(trial_id)
        if record["status"] != trials.RUNNING:
            return record
        time.sleep(0.05)
    raise AssertionError("the trial did not finish")


def test_a_trial_runs_a_b_a_b_and_leaves_the_tried_value_for_the_person(world):
    record = trials.start("n1", "d1", 2200)
    assert (record["original"], record["value"]) == (0, 2200)
    done = _until_done(record["id"])
    assert done["status"] == trials.COMPLETED
    assert [leg["label"] for leg in done["legs"]] == ["A", "B", "A", "B"]
    assert [leg["value"] for leg in done["legs"]] == [0, 2200, 0, 2200]
    assert world.changes == [0, 2200, 0, 2200]
    assert world.limit == 2200
    verdict = done["verdict"]["metrics"]
    assert verdict["power"]["measurable"] and verdict["temperature"]["measurable"]
    assert verdict["speed"]["measurable"] is False
    # Undo puts it back, once.
    undone = trials.undo(record["id"])
    assert undone["undone"] is True and world.limit == 0


def test_a_failed_leg_puts_the_setting_back(world):
    world.fail_leg = 2
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.ERROR
    assert "the engine refused" in done["message"]
    assert world.limit == 0 and done["restored"] is True


def test_cancelling_puts_the_setting_back_at_once_and_nothing_changes_after(world):
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while world.limit != 0 or not world.changes:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    # Leg A is measuring; let B be applied by the thread only if it is not stopped.
    cancelled = trials.cancel(record["id"])
    assert cancelled["status"] == trials.CANCELLED and cancelled["restored"] is True
    world.block.set()
    time.sleep(0.4)
    assert world.limit == 0
    assert trials.get_trial(record["id"])["status"] == trials.CANCELLED


def test_a_trial_a_restart_cut_short_is_put_back_by_the_sweep(world):
    world.limit = 2200  # the interrupted trial had applied B
    stale = {
        "id": "old",
        "status": trials.RUNNING,
        "setting": "gpu_clock_limit",
        "node_id": "n1",
        "node_name": "spark-01",
        "deployment_id": "d1",
        "original": 0,
        "value": 2200,
        "legs": [],
        "process": "another-process",
        "heartbeat_at": "2020-01-01T00:00:00+00:00",
    }
    trials._put(stale)
    assert trials.recover() == 1
    done = trials.get_trial("old")
    assert done["status"] == trials.INTERRUPTED and done["restored"] is True
    assert world.limit == 0


def test_a_live_trial_of_another_process_is_left_alone(world):
    fresh = {
        "id": "live",
        "status": trials.RUNNING,
        "setting": "gpu_clock_limit",
        "node_id": "n1",
        "original": 0,
        "value": 2200,
        "process": "another-process",
        "heartbeat_at": trials._now(),
    }
    trials._put(fresh)
    assert trials.recover() == 0
    assert trials.get_trial("live")["status"] == trials.RUNNING


def test_it_measures_only_a_chat_run_that_is_already_serving_on_the_node(world):
    world.runs["d1"]["status"] = "starting"
    with pytest.raises(trials.TrialRefused, match="already serving"):
        trials.start("n1", "d1", 2200)
    world.runs["d1"]["status"] = "running"
    world.runs["d1"]["serves"] = "embedding"
    with pytest.raises(trials.TrialRefused, match="chat run"):
        trials.start("n1", "d1", 2200)
    world.runs["d1"]["serves"] = "chat"
    with pytest.raises(trials.TrialRefused, match="no such run"):
        trials.start("n1", "nope", 2200)
    with pytest.raises(trials.TrialRefused, match="no such node"):
        trials.start("zz", "d1", 2200)
    assert trials.eligible_runs(world.node)[0]["deployment_id"] == "d1"
    assert world.changes == []


def test_the_value_must_differ_and_one_trial_measures_a_node_at_a_time(world):
    world.limit = 2200
    with pytest.raises(trials.TrialRefused, match="already has that value"):
        trials.start("n1", "d1", 2200)
    world.limit = 0
    world.block.clear()
    first = trials.start("n1", "d1", 2200)
    with pytest.raises(trials.TrialBusy):
        trials.start("n1", "d1", 2000)
    trials.cancel(first["id"])
    world.block.set()


# -- The HTTP layer ------------------------------------------------------------


@pytest.fixture
def api(monkeypatch):
    from fastapi.testclient import TestClient

    from spark_pulse.app import create_app
    from spark_pulse.mock import helper_sim, node_registry

    monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "spark-with-helper")
    helper_sim.reset()
    node_registry.reset()
    with TestClient(create_app()) as client:
        yield client
    helper_sim.reset()
    node_registry.reset()


def test_the_routes_say_what_cannot_be_measured(api):
    node = api.get("/api/nodes").json()[0]
    runs = api.get("/api/trials/runs", params={"node_id": node["id"]}).json()
    assert runs["runs"] == [] and runs["minutes"] == trials.TRIAL_MINUTES
    assert api.get("/api/trials/runs", params={"node_id": "nope"}).status_code == 404
    refused = api.post(
        "/api/trials",
        json={"node_id": node["id"], "deployment_id": "nope", "value": 2200},
    )
    assert refused.status_code == 400 and "no such run" in refused.json()["detail"]
    assert api.get("/api/trials/nope").status_code == 404
    assert api.post("/api/trials/nope/cancel").status_code == 404
    assert api.post("/api/trials/nope/undo").status_code == 404
    assert api.get("/api/trials").json()["trials"] == []


def test_a_finished_trial_is_listed_and_read_back(api):
    stored = {
        "id": "t1",
        "status": trials.COMPLETED,
        "node_id": "n9",
        "started_at": "2026-12-27T10:00:00+00:00",
        "legs": [],
    }
    trials._put(stored)
    assert api.get("/api/trials/t1").json()["status"] == "completed"
    assert [
        t["id"]
        for t in api.get("/api/trials", params={"node_id": "n9"}).json()["trials"]
    ] == ["t1"]
    assert api.get("/api/trials", params={"node_id": "other"}).json()["trials"] == []
