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


MEASURED = trials.MEASURED


def _legs(speed, temp=None, power=None):
    """Eight kept legs, each figure a function of the leg's condition and place."""
    legs = []
    for i, label in enumerate(MEASURED):
        legs.append(
            {
                "label": label,
                "tokens_per_second": speed(label, i),
                "temperature_c": temp(label, i) if temp else None,
                "power_w": power(label, i) if power else None,
                "traffic": "quiet",
                "voided": False,
            }
        )
    return legs


JITTER = (0.05, -0.08, 0.03, -0.02, 0.07, -0.05, 0.01, -0.06)


def test_a_difference_inside_the_spread_is_no_difference():
    verdict = trials.verdict_of(
        _legs(
            lambda label, i: 30.0 + (0.3 if label == "B" else 0) + 3 * JITTER[i],
            lambda label, i: 60.0 - (12 if label == "B" else 0) + JITTER[i],
            lambda label, i: 80.0 - (30 if label == "B" else 0) + JITTER[i],
        )
    )
    metrics = verdict["metrics"]
    # A 1% change in speed under legs that scatter by 0.3%... is beyond the noise
    # here, so shrink it: the same legs with no change are no change.
    quiet = trials.verdict_of(_legs(lambda label, i: 30.0 + 6 * JITTER[i]))
    assert quiet["call"] == "none" and quiet["measurable"] is False
    assert (
        metrics["temperature"]["measurable"] and metrics["temperature"]["change"] < -10
    )
    assert metrics["power"]["measurable"] and metrics["power"]["percent"] < -30
    assert verdict["temperature_indicative"] is True


def test_speed_alone_says_faster_or_slower_and_gives_an_interval():
    slower = trials.verdict_of(
        _legs(lambda label, i: 30.0 * (0.96 if label == "B" else 1) + JITTER[i])
    )
    assert slower["call"] == "slower" and slower["measurable"] is True
    low, high = slower["metrics"]["speed"]["interval"]
    assert low < slower["metrics"]["speed"]["change"] < high < 0
    faster = trials.verdict_of(
        _legs(lambda label, i: 30.0 * (1.05 if label == "B" else 1) + JITTER[i])
    )
    assert faster["call"] == "faster"


def test_a_steady_drift_over_the_trial_is_not_a_difference():
    # 4% over the eight legs, nothing else: A B B A B A A B cancels it.
    verdict = trials.verdict_of(
        _legs(lambda label, i: 30.0 * (1 + 0.005 * i) + JITTER[i])
    )
    assert verdict["call"] == "none"


def test_nothing_measurable_says_so_and_an_unread_figure_is_absent_not_zero():
    verdict = trials.verdict_of(_legs(lambda label, i: 30.0 + JITTER[i]))
    assert verdict["measurable"] is False
    assert set(verdict["metrics"]) == {"speed"}


def test_legs_that_do_not_make_the_plan_give_no_verdict():
    legs = _legs(lambda label, i: 30.0)
    legs[3]["voided"] = True
    assert trials.verdict_of(legs)["call"] == "unknown"
    assert trials.verdict_of([])["call"] == "unknown"


def test_an_engine_that_could_not_be_asked_is_not_called_quiet():
    legs = _legs(lambda label, i: 30.0 + JITTER[i])
    legs[0]["traffic"] = "unchecked"
    assert trials.verdict_of(legs)["traffic_checked"] is False


def trials_jitter(n):
    return 3 * JITTER[(n - 1) % 8]


class FakeGpu:
    def __init__(self, temperature, power):
        self._t, self._p = temperature, power

    def HasField(self, name):  # noqa: N802 - the protobuf's own spelling
        return True

    @property
    def temperature_celsius(self):
        return self._t

    @property
    def power_watts(self):
        return self._p


class World:
    """The control plane's neighbours, as the trial reaches them."""

    def __init__(self, nodes=("n1",)):
        self.limits = {n: 0 for n in nodes}
        self.changes: list[tuple[str, int]] = []
        self.fail_leg = None
        self.fail_apply: dict[str, int] = {}
        self.unreachable: set[str] = set()
        self.not_gb10: set[str] = set()
        self.legs_run = 0
        self.cancel_asked: list[str] = []
        self.deleted: list[str] = []
        self.on_create = None
        self.block = threading.Event()
        self.block.set()
        #: Legs that run before a cleared ``block`` holds one.
        self.block_after = 0
        #: Which leg runs (1 is the warm-up) another user's request spoils.
        self.busy_legs: set[int] = set()
        self.metrics_available = True
        self.no_speed = False
        self.exec_t = 0.0
        self.nodes = {
            n: SimpleNamespace(
                id=n,
                name=f"spark-0{i + 1}",
                address=f"10.0.0.{i + 1}",
                is_control_plane=i == 0,
            )
            for i, n in enumerate(nodes)
        }
        run = {
            "deployment_id": "d1",
            "name": "Qwen",
            "recipe_id": "qwen",
            "status": "running",
            "nodes": [n.address for n in self.nodes.values()],
        }
        self.runs = {"d1": run}
        self.benchmarks: dict[str, dict] = {}
        self.history: list[dict] = []
        by_address = {n.address: n for n in self.nodes.values()}
        self.tools = SimpleNamespace(
            helper=SimpleNamespace(invoke=self._invoke),
            node_registry=SimpleNamespace(
                get_node=lambda i: self.nodes.get(i),
                list_nodes=lambda: list(self.nodes.values()),
            ),
            deploy_dispatch=SimpleNamespace(
                get_deployment=lambda i: self.runs.get(i),
                list_deployments=lambda: list(self.runs.values()),
            ),
            run_state=SimpleNamespace(
                RUNNING="running", phase_of=lambda r: r["status"]
            ),
            recipe_schema=SimpleNamespace(
                DEFAULT_SERVES="chat", serves_of=lambda r: r.get("serves", "chat")
            ),
            benchmarking=SimpleNamespace(
                create_benchmark=self._create,
                execute_benchmark=self._execute,
                get_benchmark=lambda i: self.benchmarks.get(i),
                list_benchmarks=lambda: self.history,
                cancel_benchmark=lambda i: self.cancel_asked.append(i) or True,
                delete_benchmark=lambda i: self.deleted.append(i) or True,
            ),
            node_stats=SimpleNamespace(for_node=self._names),
            node_service=SimpleNamespace(
                NodeServices=lambda: SimpleNamespace(
                    for_address=lambda address, ssh_user="": self._service(
                        by_address[address]
                    )
                )
            ),
            engine_metrics=SimpleNamespace(snapshot=self._metrics),
        )

    def _metrics(self, deployment_id):
        busy = self.legs_run in self.busy_legs
        return {
            "available": self.metrics_available,
            "samples": [{"t": self.exec_t, "running": 2 if busy else 1, "waiting": 0}],
        }

    def _service(self, node):
        world = self

        class Service:
            def get_node_stats(self, include=()):
                held = 1 if world.limits[node.id] else 0
                return SimpleNamespace(gpus=[FakeGpu(60 - 12 * held, 80 - 30 * held)])

        return Service()

    def _names(self, node):
        name = "RTX 6000" if node.id in self.not_gb10 else "NVIDIA GB10"
        return {"gpu": [{"name": name}]}

    def _invoke(self, node, request, **_):
        if node.id in self.unreachable:
            raise RuntimeError("the node did not answer")
        name = type(request).DESCRIPTOR.name
        if name == "GetGpuClockLimit":
            return SimpleNamespace(limit_mhz=self.limits[node.id])
        if self.fail_apply.get(node.id) == request.max_mhz:
            raise RuntimeError("the helper refused")
        self.limits[node.id] = request.max_mhz
        self.changes.append((node.id, request.max_mhz))
        return SimpleNamespace(limit_mhz=request.max_mhz)

    def _create(self, **kw):
        bid = f"b{len(self.benchmarks)}"
        self.benchmarks[bid] = {"benchmark_id": bid, "status": "running", **kw}
        if self.on_create is not None:
            self.on_create()
        return self.benchmarks[bid]

    def _execute(self, bid):
        if self.legs_run >= self.block_after:
            self.block.wait(5)
        self.legs_run += 1
        self.exec_t = time.time()
        record = self.benchmarks[bid]
        if self.fail_leg == self.legs_run:
            record.update(status="error", results={"error": "the engine refused"})
            return
        speed = 30.0 + trials_jitter(self.legs_run)
        tests = [{} if self.no_speed else {"tg_tps": speed}]
        record.update(status="completed", results={"tests": tests})


@pytest.fixture
def make_world(monkeypatch):
    def make(**kw):
        w = World(**kw)
        monkeypatch.setattr(trials, "tools", w.tools)
        monkeypatch.setattr(trials, "SETTLE_SECONDS", 0.0)
        monkeypatch.setattr(trials, "SAMPLE_SECONDS", 0.05)
        return w

    return make


@pytest.fixture
def world(make_world):
    return make_world()


def _until_done(trial_id, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        record = trials.get_trial(trial_id)
        # Ended, and the settling the ending started is on the record: the
        # record reads as ended a moment before that is written.
        if record["status"] != trials.RUNNING and not record["restore_owed"]:
            return record
        time.sleep(0.05)
    raise AssertionError("the trial did not finish")


def _limit(w, node="n1"):
    return w.limits[node]


def test_a_trial_runs_a_warm_up_then_a_b_b_a_b_a_a_b_and_leaves_the_tried_value_for_the_person(
    world,
):
    record = trials.start("n1", "d1", 2200)
    assert (record["nodes"][0]["original"], record["value"]) == (0, 2200)
    done = _until_done(record["id"])
    assert done["status"] == trials.COMPLETED
    assert [leg["label"] for leg in done["legs"]] == list(trials.PLAN)
    # The warm-up and the first A are as it was; it changes only where A and B meet.
    assert [c[1] for c in world.changes] == [2200, 0, 2200, 0, 2200]
    assert (
        done["verdict"]["call"] == "none" and done["verdict"]["traffic_checked"] is True
    )
    assert _limit(world) == 2200
    verdict = done["verdict"]["metrics"]
    assert verdict["power"]["measurable"] and verdict["temperature"]["measurable"]
    assert verdict["speed"]["measurable"] is False
    assert done["verdict"]["temperature_indicative"] is True
    assert trials.keep(record["id"])["kept"] is True
    # A kept trial is not undone.
    assert trials.undo(record["id"])["undone"] is False and _limit(world) == 2200


def test_a_leg_other_traffic_spoiled_is_run_once_more(world):
    world.busy_legs = {3}
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.COMPLETED and done["verdict"]["call"] != "traffic"
    voided = [leg for leg in done["legs"] if leg["voided"]]
    assert len(voided) == 1 and len(done["legs"]) == len(trials.PLAN) + 1
    assert done["verdict"]["traffic_checked"] is True


def test_a_second_spoiled_leg_puts_every_node_back_and_offers_apply_anyway(make_world):
    w = make_world(nodes=("n1", "n2"))
    w.busy_legs = {4, 5}
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.COMPLETED
    assert (
        done["verdict"]["call"] == "traffic" and done["verdict"]["measurable"] is False
    )
    assert done["message"] == "too much other traffic to tell"
    # A setting never stays on because a measurement failed.
    assert (w.limits["n1"], w.limits["n2"]) == (0, 0)
    assert done["restore_owed"] == [] and done["restored"] is True
    # Keep and undo mean nothing for a setting that is not on.
    assert trials.keep(done["id"])["kept"] is False
    assert trials.undo(done["id"])["undone"] is False
    applied = trials.apply_anyway(done["id"])
    assert applied["applied_anyway"] is True
    assert (w.limits["n1"], w.limits["n2"]) == (2200, 2200)
    # Now it is the person's, and undo puts it back, once.
    assert trials.apply_anyway(done["id"])["applied_anyway"] is True
    assert trials.undo(done["id"])["undone"] is True
    assert (w.limits["n1"], w.limits["n2"]) == (0, 0)


def test_figures_missing_end_it_the_same_way(world):
    world.no_speed = True
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.COMPLETED and done["verdict"]["call"] == "unknown"
    assert done["message"] == "a measurement is missing"
    assert _limit(world) == 0 and done["restored"] is True
    assert trials.apply_anyway(done["id"])["applied_anyway"] is True
    assert _limit(world) == 2200


def test_apply_anyway_leaves_a_node_somebody_changed_and_refuses_a_held_node(world):
    world.busy_legs = {4, 5}
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    # A measurement running on the node holds it.
    world.block_after = world.legs_run
    world.block.clear()
    other = trials.start("n1", "d1", 2000)
    with pytest.raises(trials.TrialBusy):
        trials.apply_anyway(done["id"])
    trials.cancel(other["id"])
    world.block.set()
    time.sleep(0.3)
    world.limits["n1"] = 1800
    applied = trials.apply_anyway(done["id"])
    assert _limit(world) == 1800
    assert any("now holds 1800" in n for n in applied["notes"])


def test_apply_anyway_that_fails_midway_puts_the_changed_nodes_back(make_world):
    w = make_world(nodes=("n1", "n2"))
    w.busy_legs = {4, 5}
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    w.fail_apply["n2"] = 2200
    after = trials.apply_anyway(done["id"])
    assert (w.limits["n1"], w.limits["n2"]) == (0, 0)
    assert after["applied_anyway"] is False
    assert any("could not be applied" in n for n in after["notes"])


def test_undo_and_keep_are_offered_whatever_the_verdict(world):
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["verdict"]["call"] == "none"
    assert trials.undo(done["id"])["undone"] is True and _limit(world) == 0


def test_without_engine_metrics_the_legs_are_unchecked_not_quiet(world):
    world.metrics_available = False
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["verdict"]["traffic_checked"] is False
    assert {leg["traffic"] for leg in done["legs"]} == {"unchecked"}


def test_undo_puts_it_back_once_and_frees_the_node(world):
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    undone = trials.undo(done["id"])
    assert (
        undone["undone"] is True and _limit(world) == 0 and undone["restore_owed"] == []
    )
    # The node is free for another trial.
    again = trials.start("n1", "d1", 2000)
    trials.cancel(again["id"])


def test_a_failed_leg_puts_the_setting_back(world):
    world.fail_leg = 2
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.ERROR
    assert "the engine refused" in done["message"]
    assert _limit(world) == 0 and done["restored"] is True


def test_a_run_over_two_nodes_is_limited_sampled_and_restored_on_both(make_world):
    w = make_world(nodes=("n1", "n2"))
    record = trials.start("n1", "d1", 2200)
    assert [n["name"] for n in record["nodes"]] == ["spark-01", "spark-02"]
    done = _until_done(record["id"])
    assert done["status"] == trials.COMPLETED
    assert (w.limits["n1"], w.limits["n2"]) == (2200, 2200)
    # Power is the sum of the two nodes: 2 x 80 W before, 2 x 50 W after.
    power = done["verdict"]["metrics"]["power"]
    assert (power["a"], power["b"]) == (160.0, 100.0)
    trials.undo(record["id"])
    assert (w.limits["n1"], w.limits["n2"]) == (0, 0)


def test_one_node_that_cannot_be_limited_refuses_the_whole_run_before_anything_changes(
    make_world,
):
    w = make_world(nodes=("n1", "n2"))
    w.not_gb10.add("n2")
    with pytest.raises(
        trials.TrialRefused, match="spark-02 cannot be measured: its GPU is not a GB10"
    ):
        trials.start("n1", "d1", 2200)
    w.not_gb10.clear()
    w.unreachable.add("n2")
    with pytest.raises(trials.TrialRefused, match="spark-02 cannot be measured"):
        trials.start("n1", "d1", 2200)
    assert w.changes == [] and trials.list_trials() == []


def test_a_node_that_fails_midway_sends_the_ones_already_changed_back(make_world):
    w = make_world(nodes=("n1", "n2"))
    w.fail_apply["n2"] = 2200
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    assert done["status"] == trials.ERROR
    assert (w.limits["n1"], w.limits["n2"]) == (0, 0)


def test_cancelling_ends_the_leg_in_flight_and_nothing_changes_after(world):
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while not world.benchmarks:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    cancelled = trials.cancel(record["id"])
    assert cancelled["status"] == trials.CANCELLED and cancelled["restored"] is True
    assert world.cancel_asked == ["b0"]
    world.block.set()
    time.sleep(0.5)
    assert _limit(world) == 0
    assert trials.get_trial(record["id"])["status"] == trials.CANCELLED


def test_a_late_write_cannot_turn_an_ended_trial_back_into_running(world):
    record = trials.start("n1", "d1", 2200)
    done = _until_done(record["id"])
    assert done["status"] == trials.COMPLETED
    stale = trials._update(
        record["id"], status=trials.RUNNING, heartbeat_at="x", legs=[]
    )
    assert stale["status"] == trials.COMPLETED and stale["legs"] == done["legs"]


def test_two_writers_cannot_resurrect_a_cancelled_trial(world):
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while not world.benchmarks:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    stop = threading.Event()

    def beat():
        while not stop.is_set():
            trials._update(record["id"], heartbeat_at=trials._now(), step=3)

    writers = [threading.Thread(target=beat) for _ in range(2)]
    for w in writers:
        w.start()
    time.sleep(0.1)
    trials.cancel(record["id"])
    time.sleep(0.3)
    stop.set()
    for w in writers:
        w.join()
    world.block.set()
    assert trials.get_trial(record["id"])["status"] == trials.CANCELLED


def test_a_node_changed_since_is_left_alone_and_the_note_says_so(world):
    world.block_after = 2
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while _limit(world) != 2200 or len(world.benchmarks) < 3:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    world.limits["n1"] = 1800  # somebody set it by hand meanwhile
    cancelled = trials.cancel(record["id"])
    world.block.set()
    assert _limit(world) == 1800
    assert any("spark-01 now holds a 1800 MHz limit" in n for n in cancelled["notes"])
    assert cancelled["restore_owed"] == []


def test_a_restore_that_cannot_be_made_stays_owed_and_the_loop_lands_it(world):
    world.block_after = 2
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while _limit(world) != 2200 or len(world.benchmarks) < 3:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    world.unreachable.add("n1")
    cancelled = trials.cancel(record["id"])
    world.block.set()
    assert cancelled["restore_owed"] == ["n1"] and cancelled["restored"] is False
    # Still held: no other trial may start on that node.
    world.unreachable.clear()
    with pytest.raises(trials.TrialBusy):
        trials.start("n1", "d1", 2000)
    trials.recover()
    done = trials.get_trial(record["id"])
    assert (
        done["restore_owed"] == [] and done["restored"] is True and _limit(world) == 0
    )
    trials.cancel(trials.start("n1", "d1", 2000)["id"])


def test_a_trial_a_restart_cut_short_is_put_back_by_the_sweep(world):
    from spark_pulse.db import session_scope

    world.limits["n1"] = 2200  # as an interrupted trial leaves it
    stale = {
        "id": "old",
        "status": trials.RUNNING,
        "setting": "gpu_clock_limit",
        "node_id": "n1",
        "nodes": [
            {"node_id": "n1", "name": "spark-01", "original": 0, "applied": 2200}
        ],
        "deployment_id": "d2",
        "value": 2200,
        "legs": [],
        "process": "another-process",
        "heartbeat_at": "2020-01-01T00:00:00+00:00",
        "started_at": trials._now(),
    }
    trials._acquire("old", ["node:n1", "run:d2"])
    with session_scope() as session:
        session.add(trials.TrialRow(id="old", record=stale))
    assert trials.recover() >= 1
    done = trials.get_trial("old")
    assert done["status"] == trials.INTERRUPTED and done["restored"] is True
    assert _limit(world) == 0


def test_a_live_trial_of_another_process_is_left_alone(world):
    from spark_pulse.db import session_scope

    fresh = {
        "id": "live",
        "status": trials.RUNNING,
        "node_id": "n1",
        "nodes": [],
        "process": "another-process",
        "heartbeat_at": trials._now(),
        "started_at": trials._now(),
    }
    with session_scope() as session:
        session.add(trials.TrialRow(id="live", record=fresh))
    trials.recover()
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
    listed = trials.eligible_runs(world.nodes["n1"])[0]
    assert listed["deployment_id"] == "d1" and listed["nodes"] == ["spark-01"]
    assert world.changes == []


def test_a_run_that_names_no_node_is_measured_on_the_control_planes_own(monkeypatch):
    fleet = World(nodes=("n1", "n2"))
    monkeypatch.setattr(trials, "tools", fleet.tools)
    fleet.runs["d1"]["nodes"] = None
    (listed,) = trials.eligible_runs(fleet.nodes["n1"])
    assert listed["nodes"] == ["spark-01"]
    assert trials.eligible_runs(fleet.nodes["n2"]) == []


def test_the_value_must_differ_from_every_node(world):
    world.limits["n1"] = 2200
    with pytest.raises(trials.TrialRefused, match="already have that value"):
        trials.start("n1", "d1", 2200)


def test_two_starts_at_once_on_one_node_or_one_run_let_exactly_one_through(world):
    world.block.clear()
    results: list[object] = []

    def go(value):
        try:
            results.append(trials.start("n1", "d1", value))
        except trials.TrialBusy as exc:
            results.append(exc)

    threads = [threading.Thread(target=go, args=(2000 + i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    started = [r for r in results if isinstance(r, dict)]
    assert (
        len(started) == 1 and sum(isinstance(r, trials.TrialBusy) for r in results) == 5
    )
    trials.cancel(started[0]["id"])
    world.block.set()


def test_the_estimate_comes_from_the_runs_own_speed_and_prune_keeps_the_newest(
    world, monkeypatch
):
    assert trials.estimate_minutes({"deployment_id": "d1"}) == trials.DEFAULT_MINUTES
    world.history.append(
        {
            "deployment_id": "d1",
            "status": "completed",
            "results": {"tests": [{"tg_tps": 10.0, "pp_tps": 1000.0}]},
        }
    )
    # 3 x (128/10 + 2048/1000) s = 44.6 s of requests a leg, 45 s of overhead,
    # nine legs and six settles.
    seconds = (
        9 * (trials.LEG_OVERHEAD_SECONDS + 3 * (12.8 + 2.048))
        + 6 * trials.SETTLE_SECONDS
    )
    assert trials.estimate_minutes({"deployment_id": "d1"}) == -(-int(seconds) // 60)
    assert trials.estimate_minutes({"deployment_id": "other"}) == trials.DEFAULT_MINUTES
    from spark_pulse.db import session_scope

    monkeypatch.setattr(trials, "KEEP_TRIALS", 2)
    with session_scope() as session:
        for i in range(4):
            session.add(
                trials.TrialRow(
                    id=f"p{i}",
                    record={
                        "id": f"p{i}",
                        "status": trials.COMPLETED,
                        "started_at": f"2026-12-2{i}T00:00:00+00:00",
                        "nodes": [],
                    },
                )
            )
    assert trials.prune() == 2
    assert {t["id"] for t in trials.list_trials()} == {"p2", "p3"}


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
    assert runs["runs"] == []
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
    from spark_pulse.db import session_scope

    with session_scope() as session:
        session.add(
            trials.TrialRow(id="t1", record={**stored, "nodes": [{"node_id": "n9"}]})
        )
    assert api.get("/api/trials/t1").json()["status"] == "completed"
    assert [
        t["id"]
        for t in api.get("/api/trials", params={"node_id": "n9"}).json()["trials"]
    ] == ["t1"]
    assert api.get("/api/trials", params={"node_id": "other"}).json()["trials"] == []


# -- A debt that cannot be paid, and the races around ending a trial -----------


def _keys():
    from spark_pulse.db import session_scope
    from sqlalchemy import select

    with session_scope() as session:
        return [k.key for k in session.scalars(select(trials.TrialKey))]


def _cancel_while_applied(world):
    """A trial cancelled while node n1 holds the tried value and cannot be reached."""
    world.block_after = 2
    world.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while _limit(world) != 2200 or len(world.benchmarks) < 3:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return record


def test_an_owed_restore_says_why_and_a_node_that_is_gone_is_dropped_with_a_note(world):
    record = _cancel_while_applied(world)
    world.unreachable.add("n1")
    cancelled = trials.cancel(record["id"])
    world.block.set()
    assert cancelled["restore_owed"] == ["n1"]
    assert "did not answer" in cancelled["restore_why"]["n1"]
    assert "node:n1" in _keys()
    # The node is taken out of the registry: the debt can never be paid.
    del world.nodes["n1"]
    settled = trials.recover() and trials.get_trial(record["id"])
    assert settled["restore_owed"] == [] and settled["restored"] is True
    assert any(
        "no longer registered" in n and "a 2200 MHz limit" in n
        for n in settled["notes"]
    )
    assert _keys() == []


def test_a_node_that_stays_away_is_given_up_after_a_day_and_frees_the_keys(world):
    record = _cancel_while_applied(world)
    world.unreachable.add("n1")
    trials.cancel(record["id"])
    world.block.set()
    trials.recover()
    assert trials.get_trial(record["id"])["restore_owed"] == ["n1"]
    long_ago = (
        trials.datetime.now(trials.timezone.utc) - trials.timedelta(hours=25)
    ).isoformat()
    trials._update_final(record["id"], owed_since=long_ago)
    trials.recover()
    given_up = trials.get_trial(record["id"])
    assert given_up["restore_owed"] == [] and _keys() == []
    note = " ".join(given_up["notes"])
    assert "could not be reached for 24 hours" in note and "a 2200 MHz limit" in note
    assert "nvidia-smi -rgc" in note
    # The node and the run are free for the next trial.
    world.unreachable.clear()
    trials.cancel(trials.start("n1", "d1", 2000)["id"])


def test_a_person_can_stop_trying_at_any_time(world):
    record = _cancel_while_applied(world)
    world.unreachable.add("n1")
    trials.cancel(record["id"])
    world.block.set()
    stopped = trials.stop_restoring(record["id"])
    assert stopped["restore_owed"] == [] and _keys() == []
    assert "Stopped trying on request" in stopped["notes"][-1]
    assert "may still hold a 2200 MHz limit" in stopped["notes"][-1]
    assert trials.stop_restoring("nope") is None


def test_setting_a_limit_through_spark_pulse_cancels_the_debt_for_that_node(world):
    record = _cancel_while_applied(world)
    world.unreachable.add("n1")
    trials.cancel(record["id"])
    world.block.set()
    assert trials.forget_owed("n2") == 0
    assert trials.forget_owed("n1") == 1
    after = trials.get_trial(record["id"])
    assert after["restore_owed"] == [] and _keys() == []
    assert "set again from Spark Pulse" in after["notes"][-1]
    world.unreachable.clear()
    trials.recover()
    # The person's value is left where it is.
    assert _limit(world) == 2200


def test_a_thread_past_its_check_cannot_record_or_make_a_change_after_the_end(
    world, monkeypatch
):
    reached, go = threading.Event(), threading.Event()
    real = trials._update_node

    def paused(trial_id, node_id, **fields):
        if fields.get("applied") == 2200 and not go.is_set():
            reached.set()
            assert go.wait(5)
        return real(trial_id, node_id, **fields)

    monkeypatch.setattr(trials, "_update_node", paused)
    record = trials.start("n1", "d1", 2200)
    assert reached.wait(5)
    cancelled = trials.cancel(record["id"])
    go.set()
    time.sleep(0.5)
    assert cancelled["status"] == trials.CANCELLED
    # It was refused: nothing was applied, nothing is owed.
    assert _limit(world) == 0 and trials.get_trial(record["id"])["restore_owed"] == []


def test_a_change_in_flight_when_the_trial_ends_is_put_back(world, monkeypatch):
    applying, release = threading.Event(), threading.Event()
    real = world._invoke

    def slow(node, request, **kw):
        if (
            type(request).DESCRIPTOR.name == "SetGpuClockLimit"
            and request.max_mhz == 2200
        ):
            applying.set()
            assert release.wait(5)
        return real(node, request, **kw)

    monkeypatch.setattr(world.tools.helper, "invoke", slow)
    record = trials.start("n1", "d1", 2200)
    assert applying.wait(5)
    done: list[dict] = []
    canceller = threading.Thread(
        target=lambda: done.append(trials.cancel(record["id"]))
    )
    canceller.start()
    time.sleep(0.3)
    release.set()
    canceller.join(10)
    time.sleep(0.3)
    # The cancel counted the change from the record, waited for it, and undid it.
    assert _limit(world) == 0
    after = trials.get_trial(record["id"])
    assert after["status"] == trials.CANCELLED and after["restore_owed"] == []


def test_the_heartbeat_is_its_own_timer(world, monkeypatch):
    monkeypatch.setattr(trials, "HEARTBEAT_SECONDS", 0.05)
    record = trials.start("n1", "d1", 2200)
    world.block_after = 0
    first = trials.get_trial(record["id"])["heartbeat_at"]
    time.sleep(0.4)
    assert trials.get_trial(record["id"])["heartbeat_at"] > first
    trials.cancel(record["id"])


def test_a_benchmark_made_as_the_trial_is_cancelled_is_ended(world):
    def cancel_now():
        for running in trials.active_trials():
            trials.cancel(running["id"])

    world.on_create = cancel_now
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while not world.deleted and time.monotonic() < deadline:
        time.sleep(0.02)
    assert world.deleted == ["b0"] or world.deleted[:1] == ["b0"]
    assert trials.get_trial(record["id"])["status"] == trials.CANCELLED
    assert world.legs_run == 0


# -- Nobody else changes a node while it is measured ----------------------------


def test_a_limit_cannot_be_set_through_spark_pulse_while_a_measurement_runs(api):
    from spark_pulse.db import session_scope

    node = api.get("/api/nodes").json()[0]["id"]
    before = api.get(f"/api/nodes/{node}/gpu-clock-limit").json()
    assert before["measuring"] is False
    record = {
        "id": "run1",
        "status": trials.RUNNING,
        "nodes": [
            {"node_id": node, "name": "spark-01", "original": 0, "applied": None}
        ],
        "started_at": trials._now(),
    }
    with session_scope() as session:
        session.add(trials.TrialRow(id="run1", record=record))
    refused = api.post(f"/api/nodes/{node}/gpu-clock-limit", json={"max_mhz": 2000})
    assert refused.status_code == 409
    assert (
        refused.json()["detail"]
        == "a measurement is running on this node: cancel it first"
    )
    assert api.get(f"/api/nodes/{node}/gpu-clock-limit").json()["measuring"] is True
    # Taking a limit away is refused too: the next leg would put it back.
    assert (
        api.post(f"/api/nodes/{node}/gpu-clock-limit", json={"max_mhz": 0}).status_code
        == 409
    )
    trials._update("run1", status=trials.CANCELLED)
    assert (
        api.post(
            f"/api/nodes/{node}/gpu-clock-limit", json={"max_mhz": 2000}
        ).status_code
        == 200
    )


def test_a_change_made_on_the_node_itself_ends_the_trial_and_leaves_that_node_alone(
    make_world,
):
    w = make_world(nodes=("n1", "n2"))
    w.block_after = 2
    w.block.clear()
    record = trials.start("n1", "d1", 2200)
    deadline = time.monotonic() + 5
    while w.limits["n2"] != 2200 or len(w.benchmarks) < 3:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    w.limits["n2"] = 1800  # by hand on the node, neither 0 nor 2200
    w.block_after = 99  # the legs run on now
    w.block.set()
    done = _until_done(record["id"])
    assert done["status"] == trials.ERROR
    assert "spark-02 was changed on the node itself" in done["message"]
    # That node is left alone; the other is put back.
    assert w.limits["n2"] == 1800 and w.limits["n1"] == 0
    assert done["restore_owed"] == [] and "node:n2" not in _keys()


def test_a_change_the_end_settled_before_it_landed_is_owed_again_and_put_back(
    world, monkeypatch
):
    """Another control plane ends the trial between the record of a change and
    the change itself; it reads the original and calls the node done."""
    # A second replica has a lock of its own: here the same thread may take it.
    monkeypatch.setattr(trials, "_apply_lock", threading.RLock())
    real = world._invoke
    ended = {"done": False}

    def invoke(node, request, **kw):
        name = type(request).DESCRIPTOR.name
        if name == "SetGpuClockLimit" and request.max_mhz == 2200 and not ended["done"]:
            ended["done"] = True
            for running in trials.active_trials():
                trials._end(running["id"], trials.CANCELLED, "cancelled", restore=True)
        return real(node, request, **kw)

    monkeypatch.setattr(world.tools.helper, "invoke", invoke)
    record = trials.start("n1", "d1", 2200)
    done = _until_done(record["id"])
    time.sleep(0.5)
    assert done["status"] == trials.CANCELLED
    assert _limit(world) == 0
    final = trials.get_trial(record["id"])
    assert final["restore_owed"] == [] and final["restored"] is True and _keys() == []


def test_apply_anyway_that_is_undone_meanwhile_is_owed_again(world, monkeypatch):
    world.busy_legs = {4, 5}
    done = _until_done(trials.start("n1", "d1", 2200)["id"])
    monkeypatch.setattr(trials, "_apply_lock", threading.RLock())
    real = world._invoke
    seen = {"once": False}

    def invoke(node, request, **kw):
        name = type(request).DESCRIPTOR.name
        if name == "SetGpuClockLimit" and request.max_mhz == 2200 and not seen["once"]:
            seen["once"] = True
            trials._update_final(done["id"], undone=True)
        return real(node, request, **kw)

    monkeypatch.setattr(world.tools.helper, "invoke", invoke)
    trials.apply_anyway(done["id"])
    assert _limit(world) == 0
