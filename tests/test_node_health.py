"""The health sweep (#271): the doctor's light checks on every node, kept.

The checks themselves are the doctor's and are tested there; here are the
sweep's own properties: one typed read per node, the light tier only, the last
result kept and marked stale for a node that cannot be asked, the delta readings
stored and handed back as ``ctx.previous``, no sweep while a run starts, the
schedule, and that nothing is ever sent over SSH or changes a node.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import diagnosis, doctor
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.agent.doctor_checks.node import UNIT as UNIT_NAME
from spark_pulse.mock import node_diagnosis, profiles
from spark_pulse.tools import node_health
from spark_pulse.mock.bootstrap_node import UnitState
from tests.agent_bootstrap_fixtures import USER, make_node

MUTATING = (
    "set-ntp",
    "restart",
    "chown",
    "tee ",
    "install",
    "nmcli",
    "systemctl enable",
)


class FakeService:
    """A node's agent: answers ``Diagnose`` from a simulated node, counts asks."""

    def __init__(self, node, *, fail: str = "", empty: bool = False):
        self.node = node
        self.fail = fail
        self.empty = empty
        self.requests: list[pb.Diagnose] = []

    def diagnose(self, request: pb.Diagnose) -> pb.Diagnosis:
        self.requests.append(request)
        if self.fail:
            raise RuntimeError(self.fail)
        if self.empty:
            return pb.Diagnosis()
        return node_diagnosis.answer(request, self.node, USER)


def record(node_id: str, **fields: Any) -> SimpleNamespace:
    base = dict(
        id=node_id,
        name=node_id,
        address=f"10.0.0.{abs(hash(node_id)) % 200 + 1}",
        state="healthy",
        is_control_plane=False,
        ssh_user=USER,
    )
    return SimpleNamespace(**{**base, **fields})


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    """Two registered nodes, each a simulated machine behind a fake agent."""
    nodes = {
        "a": make_node(tmp_path, host="10.0.0.1", profile=profiles.SPARK),
        "b": make_node(tmp_path, host="10.0.0.2", profile=profiles.SPARK),
    }
    for n in nodes.values():
        # The agent's own unit is running, as on a node that is being swept.
        n.units[UNIT_NAME] = UnitState(UNIT_NAME, enabled=True, active=True)
    services = {k: FakeService(n) for k, n in nodes.items()}
    records = [record("a", address="10.0.0.1"), record("b", address="10.0.0.2")]
    monkeypatch.setattr(tools.node_stats, "_registry_nodes", lambda: records)
    monkeypatch.setattr(tools.node_stats, "_node_for", lambda rec: rec)
    monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
    monkeypatch.setattr(doctor, "fabric_record_for", lambda *a, **k: None)
    monkeypatch.setattr(node_health, "_starting_keys", lambda *a: set())
    monkeypatch.setattr(node_health, "_publish", lambda *a, **k: None)

    def resolve(rec):
        return services[rec.id]

    return SimpleNamespace(
        nodes=nodes, services=services, records=records, resolve=resolve
    )


def sweep(fleet, **kw):
    return node_health.sweep_once(fleet.resolve, **kw)


def statuses(node_id: str) -> dict[str, str]:
    return {f["check"]: f["status"] for f in node_health.health_of(node_id)["findings"]}


# -- what a sweep asks and keeps ----------------------------------------------


def test_one_light_read_per_node_per_sweep(fleet):
    assert sweep(fleet) == {"a": "ok", "b": "ok"}
    for service in fleet.services.values():
        assert len(service.requests) == 1
        request = service.requests[0]
        assert request.tier == "light"
        light = {c.read for c in dc.CHECKS if c.tier == "light"}
        assert set(request.checks) <= light
        assert not request.cache_dirs and not request.tunings
        assert "engine_caches" not in request.checks


def test_a_sweep_stores_findings_with_the_time(fleet):
    sweep(fleet, clock=lambda: 1234.0)
    health = node_health.health_of("a")
    assert health["swept"] and health["checked_at"] == 1234.0
    assert not health["stale"] and health["findings"]
    assert all(f["tier"] == "light" for f in health["findings"])
    # The delta readings are stored beside the findings, not in them.
    assert all("readings" not in f for f in health["findings"])


def test_breaking_ntp_shows_within_one_sweep_and_clearing_removes_it(fleet):
    sweep(fleet)
    assert statuses("a")["time-sync"] == "ok"
    fleet.nodes["a"].with_ntp_off()
    sweep(fleet)
    assert statuses("a")["time-sync"] == "broken"
    assert statuses("b")["time-sync"] == "ok"
    fleet.nodes["a"].signals.ntp_enabled = True
    fleet.nodes["a"].signals.ntp_synchronized = True
    sweep(fleet)
    assert statuses("a")["time-sync"] == "ok"


def test_a_sweep_never_sends_a_mutating_command_or_opens_ssh(fleet, monkeypatch):
    def no_ssh(*_a, **_k):
        raise AssertionError("the sweep opened an SSH session")

    monkeypatch.setattr(doctor, "open_node_session", no_ssh)
    fleet.nodes["a"].with_ntp_off()
    sweep(fleet)
    sweep(fleet)
    for node in fleet.nodes.values():
        sent = " ".join(str(c.get("command", "")) for c in node.commands)
        assert not any(word in sent for word in MUTATING), sent


# -- stale ---------------------------------------------------------------------


def test_a_node_that_cannot_be_asked_keeps_its_last_result_marked_stale(fleet):
    sweep(fleet, clock=lambda: 100.0)
    before = node_health.health_of("a")["findings"]
    fleet.services["a"].fail = "stream closed"
    out = sweep(fleet, clock=lambda: 200.0)
    assert out["a"] == "stale" and out["b"] == "ok"
    health = node_health.health_of("a")
    assert health["stale"] and "stream closed" in health["reason"]
    assert health["findings"] == before
    assert health["checked_at"] == 100.0
    assert node_health.worst_status("a") == "warn"
    # It answers again: fresh, and not stale.
    fleet.services["a"].fail = ""
    sweep(fleet, clock=lambda: 300.0)
    health = node_health.health_of("a")
    assert not health["stale"] and health["checked_at"] == 300.0


def test_a_node_that_answers_no_read_is_stale_not_green(fleet):
    fleet.services["a"].empty = True
    assert sweep(fleet)["a"] == "stale"
    health = node_health.health_of("a")
    assert health["stale"] and health["findings"] == [] and health["checked_at"] is None
    assert node_health.worst_status("a") == "warn"


def test_an_agent_too_old_for_the_read_says_to_update(fleet):
    fleet.services["a"].fail = f"x {diagnosis.OUTDATED_ADVICE}"
    sweep(fleet)
    assert "update the agent" in node_health.health_of("a")["reason"]


def test_a_node_marked_dead_is_not_asked_and_is_stale(fleet):
    fleet.records[0].state = "dead"
    out = sweep(fleet)
    assert out["a"] == "skipped:dead" and not fleet.services["a"].requests
    assert node_health.health_of("a")["stale"]


def test_a_slow_node_is_left_stale_and_not_asked_again_while_it_is_out(fleet):
    gate = threading.Event()
    service = fleet.services["a"]
    real = service.diagnose

    def slow(request):
        gate.wait(5)
        return real(request)

    service.diagnose = slow
    inflight: set[str] = set()
    try:
        out = sweep(fleet, deadline=0.2, inflight=inflight)
        assert (
            out["a"] == "stale" and "no answer" in node_health.health_of("a")["reason"]
        )
        assert out["b"] == "ok"
        again = sweep(fleet, deadline=0.2, inflight=inflight)
        assert again["a"] == "skipped:inflight"
    finally:
        gate.set()


# -- deltas --------------------------------------------------------------------


def test_swap_readings_are_stored_and_handed_back_as_previous(fleet):
    node = fleet.nodes["a"]
    node.with_swap(8 * 1024 * 1024, 300_000).with_swap_activity(1000, 2000)
    sweep(fleet)
    first = statuses("a")["swap"]
    assert first == "ok"
    with node_health.session_scope() as db:
        row = db.get(node_health.NodeHealthRow, "a")
        assert row.readings["swap"] == {"pswpin": 1000.0, "pswpout": 2000.0}
    # The counters moved a lot since the last reading: now it is swapping.
    node.with_swap_activity(900_000, 900_000)
    sweep(fleet)
    found = next(
        f for f in node_health.health_of("a")["findings"] if f["check"] == "swap"
    )
    assert found["status"] == "warn" and "swapping" in found["detail"]
    # A quiet interval after that is ok again, measured from the new reading.
    sweep(fleet)
    found = next(
        f for f in node_health.health_of("a")["findings"] if f["check"] == "swap"
    )
    assert found["status"] == "ok"
    assert "since the last reading" in found["detail"]


def test_a_missed_sweep_keeps_the_baseline(fleet):
    node = fleet.nodes["a"]
    node.with_swap(8 * 1024 * 1024, 300_000).with_swap_activity(1000, 2000)
    sweep(fleet)
    fleet.services["a"].fail = "gone"
    sweep(fleet)
    fleet.services["a"].fail = ""
    node.with_swap_activity(900_000, 900_000)
    sweep(fleet)
    found = next(
        f for f in node_health.health_of("a")["findings"] if f["check"] == "swap"
    )
    assert found["status"] == "warn"


def test_judge_light_hands_each_check_its_own_previous():
    seen: dict[str, Any] = {}

    def evaluate(reads, ctx):
        seen["previous"] = ctx.previous
        return dc.Finding("swap", "ok", "x")

    check = dc.Check("swap", "host", "light", "swap", evaluate)
    request = doctor.light_request([check])
    doctor.judge_light(
        [check],
        {"swap": dc.Reads()},
        dc.CheckContext(),
        request,
        previous={"swap": {"pswpin": 1.0}},
    )
    assert seen["previous"] == {"pswpin": 1.0}


# -- skipping, pruning, fleet ----------------------------------------------------


def test_a_node_a_run_is_starting_on_is_not_asked(fleet, monkeypatch):
    monkeypatch.setattr(node_health, "_starting_keys", lambda *a: {"10.0.0.1"})
    monkeypatch.setattr(node_health, "_node_key_of", lambda rec: rec.address)
    out = sweep(fleet)
    assert out == {"a": "skipped:starting", "b": "ok"}
    assert not fleet.services["a"].requests


def test_the_starting_nodes_are_read_from_the_records(monkeypatch):
    from spark_pulse.tools import placement

    import time

    fresh = time.time() - 30
    from datetime import datetime

    stamp = datetime.fromtimestamp(fresh).isoformat()
    records = [
        {
            "id": "r1",
            "status": "starting",
            "nodes": ["10.0.0.1"],
            "created_at": stamp,
        },
        {"id": "r2", "status": "running", "nodes": ["10.0.0.2"]},
        {"id": "r3", "status": "stopped", "nodes": ["10.0.0.3"]},
    ]
    monkeypatch.setattr(placement, "_load_records", lambda: records)
    assert node_health._starting_keys() == {"10.0.0.1"}


def test_a_removed_node_is_pruned_and_forget_drops_the_row(fleet):
    sweep(fleet)
    fleet.records.pop()
    sweep(fleet)
    assert node_health.health_of("b")["swept"] is False
    node_health.forget("a")
    assert node_health.health_of("a")["swept"] is False


def test_the_fleet_check_lands_on_the_nodes_it_concerns(fleet):
    seen = {}

    class Skew:
        def __init__(self):
            self.node_ids = ("a", "b")
            self.finding = dc.Finding("fleet-skew", "warn", "kernels differ")

    def fleet_eval(readings, checks):
        seen["nodes"] = sorted(readings)
        return [Skew()]

    import spark_pulse.agent.doctor_checks as module

    original = module.evaluate_fleet
    module.evaluate_fleet = fleet_eval
    try:
        sweep(fleet)
    finally:
        module.evaluate_fleet = original
    assert seen["nodes"] == ["a", "b"]
    assert statuses("a")["fleet-skew"] == "warn" == statuses("b")["fleet-skew"]


def test_worst_status_maps_a_broken_light_finding_to_broken_never_offline(fleet):
    assert node_health.worst_status("a") == ""
    fleet.nodes["a"].with_ntp_off()
    sweep(fleet)
    assert node_health.worst_status("a") == "broken"
    assert node_health.worst_status("b") == "ok"


def test_a_frame_is_published_on_change_only(fleet, monkeypatch):
    frames: list[tuple] = []
    monkeypatch.setattr(
        node_health,
        "_publish",
        lambda node_id, rows, stale: frames.append((node_id, stale)),
    )
    sweep(fleet)
    assert sorted(frames) == [("a", False), ("b", False)]
    # The second sweep has a baseline, which words the swap check differently.
    sweep(fleet)
    frames.clear()
    sweep(fleet)
    assert frames == []
    fleet.nodes["a"].with_ntp_off()
    sweep(fleet)
    assert frames == [("a", False)]
    frames.clear()
    fleet.services["b"].fail = "gone"
    sweep(fleet)
    sweep(fleet)
    assert frames == [("b", True)]


# -- the schedule ----------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_sweeper(interval=600, jitter=7.0):
    clock = Clock()
    box = {"every": interval}
    ran: list[float] = []
    sweeper = node_health.HealthSweeper(
        clock=clock,
        interval=lambda: box["every"],
        jitter=lambda: jitter,
        sweep=lambda: ran.append(clock.now),
    )
    return sweeper, clock, box, ran


def test_the_first_sweep_waits_out_the_jitter_then_one_per_interval():
    sweeper, clock, box, ran = make_sweeper()
    assert sweeper.tick() is False  # arms the jittered first due time
    clock.now += 6.9
    assert sweeper.tick() is False and ran == []
    clock.now += 0.2
    assert sweeper.tick() is True and ran == [clock.now]
    clock.now += 599
    assert sweeper.tick() is False
    clock.now += 2
    assert sweeper.tick() is True and len(ran) == 2


def test_zero_runs_nothing_and_turning_it_on_waits_again():
    sweeper, clock, box, ran = make_sweeper(interval=0)
    for _ in range(5):
        clock.now += 10_000
        assert sweeper.tick() is False
    assert ran == []
    box["every"] = 60
    assert sweeper.tick() is False
    clock.now += 8
    assert sweeper.tick() is True


def test_a_failing_sweep_does_not_end_the_loop():
    sweeper, clock, box, ran = make_sweeper()

    def boom():
        raise RuntimeError("x")

    sweeper._sweep = boom
    sweeper.tick()
    clock.now += 8
    assert sweeper.tick() is True
    assert sweeper.sweeps == 1


def test_stopping_ends_the_thread():
    sweeper = node_health.HealthSweeper(interval=lambda: 0)
    sweeper.start()
    assert sweeper.running
    sweeper.stop()
    assert not sweeper.running


def test_the_module_start_and_stop_manage_one_sweeper():
    first = node_health.start_sampler()
    assert first.running and node_health.start_sampler() is first
    node_health.stop_sampler()
    assert not first.running
    node_health.stop_sampler()


# -- the surfaces --------------------------------------------------------------


@pytest.fixture
def client():
    with TestClient(create_app()) as c:
        yield c


def test_the_health_route_answers_for_a_node_and_404s_for_none(client):
    assert client.get("/api/nodes/nope/health").status_code == 404
    node = client.get("/api/nodes").json()[0]
    body = client.get(f"/api/nodes/{node['id']}/health").json()
    assert body["node_id"] == node["id"]
    assert set(body) >= {"findings", "checked_at", "stale", "reason", "swept"}
    assert node["health"] in ("", "ok", "warn", "broken")


def test_the_health_route_reads_the_stored_result(client):
    node = client.get("/api/nodes").json()[0]
    node_health._write(
        node["id"],
        findings=[{"check": "time-sync", "status": "broken", "detail": "x"}],
        readings={},
        checked_at=5.0,
        stale=True,
        reason="gone",
        now=6.0,
    )
    body = client.get(f"/api/nodes/{node['id']}/health").json()
    assert body["stale"] and body["reason"] == "gone"
    assert body["findings"][0]["check"] == "time-sync"
    listed = next(n for n in client.get("/api/nodes").json() if n["id"] == node["id"])
    assert listed["health"] == "broken"


# -- the setting -----------------------------------------------------------------


def test_the_setting_is_reported_and_has_its_own_allowlist(client):
    got = client.get("/api/settings").json()
    assert got["doctor"] == {"sweep_interval_seconds": 600}
    assert client.put("/api/settings", json={"doctor": {"sweep_interval_seconds": 0}})
    assert client.get("/api/settings").json()["doctor"]["sweep_interval_seconds"] == 0
    assert config.doctor_sweep_interval_seconds == 0
    assert (
        client.put(
            "/api/settings", json={"doctor": {"sweep_interval_seconds": 120}}
        ).status_code
        == 200
    )
    assert config.doctor_sweep_interval_seconds == 120


@pytest.mark.parametrize("value", [1, 59, 86_401, -5, "600", 60.5, True, None])
def test_the_setting_is_refused_outside_its_bounds(client, value):
    r = client.put("/api/settings", json={"doctor": {"sweep_interval_seconds": value}})
    if value is None:
        return
    assert r.status_code == 400


def test_another_key_in_the_doctor_block_is_refused(client):
    r = client.put("/api/settings", json={"doctor": {"auto_repair": True}})
    assert r.status_code == 400


def test_the_loop_is_registered_for_the_leader(client):
    from spark_pulse.tools import leadership

    assert "node-health" in leadership.registered_loop_names()


# -- the review's round (frames, scope, baselines, the mock) ---------------------


def test_recovering_from_stale_publishes_one_frame_even_with_the_same_findings(
    fleet, monkeypatch
):
    sweep(fleet)
    sweep(fleet)  # a baseline, so the findings stop changing
    frames: list[tuple] = []
    monkeypatch.setattr(
        node_health,
        "_publish",
        lambda node_id, rows, stale: frames.append((node_id, stale)),
    )
    fleet.services["a"].fail = "gone"
    sweep(fleet)
    assert frames == [("a", True)]
    frames.clear()
    fleet.services["a"].fail = ""
    sweep(fleet)
    assert frames == [("a", False)]
    frames.clear()
    sweep(fleet)
    assert frames == []


def test_a_node_marked_dead_publishes_when_the_stale_flag_changes_only(
    fleet, monkeypatch
):
    sweep(fleet)
    sweep(fleet)
    frames: list[tuple] = []
    monkeypatch.setattr(
        node_health,
        "_publish",
        lambda node_id, rows, stale: frames.append((node_id, stale)),
    )
    fleet.records[0].state = "dead"
    sweep(fleet)
    sweep(fleet)
    assert frames == [("a", True)]


def test_only_a_node_the_ledger_accepted_is_swept(fleet, monkeypatch):
    from spark_pulse.agent import runtime as agent_runtime

    states = {"a": "accepted", "b": "denied"}
    ledger = SimpleNamespace(get=lambda node_id: SimpleNamespace(state=states[node_id]))
    monkeypatch.setattr(
        agent_runtime,
        "current",
        lambda: SimpleNamespace(
            server=SimpleNamespace(ledger=ledger), control_node_id=""
        ),
    )
    assert sweep(fleet) == {"a": "ok"}
    assert node_health.health_of("b")["swept"] is False
    # A node awaiting approval in the registry is left out too.
    fleet.records[0].state = "awaiting_approval"
    assert sweep(fleet) == {}
    assert node_health.health_of("a")["swept"] is False


def test_a_baseline_older_than_three_intervals_is_not_handed_to_a_check(fleet):
    node = fleet.nodes["a"]
    node.with_swap(8 * 1024 * 1024, 300_000).with_swap_activity(1000, 2000)
    sweep(fleet, clock=lambda: 1000.0, interval=600)
    node.with_swap_activity(900_000, 900_000)
    # Inside a sweep and a half the jump is swapping; beyond that the swap
    # baseline is too old to say "now" (the other checks keep three intervals).
    sweep(fleet, clock=lambda: 1000.0 + 600, interval=600)
    found = {f["check"]: f for f in node_health.health_of("a")["findings"]}
    assert found["swap"]["status"] == "warn"
    node.with_swap_activity(1_800_000, 1_800_000)
    sweep(fleet, clock=lambda: 1000.0 + 600 + 901, interval=600)
    found = {f["check"]: f for f in node_health.health_of("a")["findings"]}
    assert found["swap"]["status"] == "ok"
    assert "no earlier reading" in found["swap"]["detail"]


def test_a_run_stuck_queued_or_pulling_for_hours_does_not_hold_a_node_back(
    monkeypatch,
):
    import time
    from datetime import datetime, timezone

    from spark_pulse.tools import placement

    def at(seconds_ago):
        return datetime.fromtimestamp(
            time.time() - seconds_ago, timezone.utc
        ).isoformat()

    records = [
        {"id": "r1", "status": "queued", "nodes": ["10.0.0.1"], "created_at": at(5)},
        {
            "id": "r2",
            "status": "pulling",
            "nodes": ["10.0.0.2"],
            "started_at": at(7200),
        },
        {
            "id": "r3",
            "status": "pulling",
            "nodes": ["10.0.0.3"],
            "started_at": at(60),
        },
        {
            "id": "r4",
            "status": "starting",
            "nodes": ["10.0.0.4"],
            "created_at": at(10),
        },
        # Times that cannot be read, or none: not recent, so no node is held.
        {
            "id": "r5",
            "status": "starting",
            "nodes": ["10.0.0.5"],
            "started_at": "not a time",
        },
        {"id": "r6", "status": "pulling", "nodes": ["10.0.0.6"]},
    ]
    monkeypatch.setattr(placement, "_load_records", lambda: records)
    assert node_health._starting_keys() == {"10.0.0.3", "10.0.0.4"}


def test_unknown_is_neither_warn_nor_ok(fleet):
    node_health._write(
        "a",
        findings=[{"check": "x", "status": "unknown", "detail": "?"}],
        readings={},
        checked_at=1.0,
        stale=False,
        reason="",
        now=1.0,
    )
    assert node_health.worst_status("a") == "unknown"


def test_a_shorter_interval_applies_at_the_next_tick():
    sweeper, clock, box, ran = make_sweeper(interval=86_400)
    sweeper.tick()
    clock.now += 8
    assert sweeper.tick() is True  # the jittered first sweep; due is now a day out
    box["every"] = 60
    clock.now += 61
    assert sweeper.tick() is True and len(ran) == 2


def test_the_listing_reads_health_once_and_survives_a_failed_read(client, monkeypatch):
    calls = []
    real = node_health.all_health

    def counted():
        calls.append(1)
        return real()

    monkeypatch.setattr(node_health, "all_health", counted)
    nodes = client.get("/api/nodes").json()
    assert len(calls) == 1 and all("health" in n for n in nodes)

    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(node_health, "all_health", boom)
    response = client.get("/api/nodes")
    assert response.status_code == 200
    assert all("health" not in n for n in response.json())


def test_a_simulated_node_answers_the_light_read_from_its_profile(monkeypatch):
    from spark_pulse.mock.docker import MockDockerService

    service = MockDockerService()
    service.address = "10.9.9.9"
    monkeypatch.setattr(
        tools.node_stats, "_registry_nodes", lambda: [record("sim", address="10.9.9.9")]
    )
    monkeypatch.setattr(tools.node_stats, "_node_for", lambda rec: rec)
    monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
    monkeypatch.setattr(doctor, "fabric_record_for", lambda *a, **k: None)
    monkeypatch.setattr(node_health, "_starting_keys", lambda *a: set())
    monkeypatch.setattr(node_health, "_publish", lambda *a, **k: None)
    out = node_health.sweep_once(lambda rec: service, interval=600)
    assert out == {"sim": "ok"}
    assert service.diagnoses
    health = node_health.health_of("sim")
    assert not health["stale"] and health["findings"]


def test_with_the_sweep_off_a_stored_ok_row_reads_stale_and_turning_it_on_clears_it(
    client, fleet, monkeypatch
):
    sweep(fleet, clock=lambda: 50.0)
    assert not node_health.health_of("a")["stale"]
    box = {"every": 0}
    monkeypatch.setattr(node_health, "_interval", lambda: box["every"])
    health = node_health.health_of("a")
    assert health["stale"] and health["reason"] == "the health sweep is off"
    assert health["off"] and health["checked_at"] == 50.0 and health["findings"]
    assert node_health.all_health()["a"]["stale"]
    assert node_health.worst_status("a") == "warn"
    # The route reads it the same way, and the listing draws the warn.
    node = client.get("/api/nodes").json()[0]
    node_health._write(
        node["id"],
        findings=[],
        readings={},
        checked_at=1.0,
        stale=False,
        reason="",
        now=1.0,
    )
    body = client.get(f"/api/nodes/{node['id']}/health").json()
    assert body["stale"] and body["reason"] == "the health sweep is off"
    listed = next(n for n in client.get("/api/nodes").json() if n["id"] == node["id"])
    assert listed["health"] == "warn"
    # Switched back on, the row is current again with nothing to undo.
    box["every"] = 600
    assert not node_health.health_of("a")["stale"]


# -- follow-ups (#420, #428's leftovers) ------------------------------------------


def test_the_signature_ignores_the_numbers_in_a_sentence():
    one = [{"check": "swap", "status": "ok", "detail": "1 MiB in use"}]
    two = [{"check": "swap", "status": "ok", "detail": "2 MiB in use"}]
    assert node_health._signature(one, False) == node_health._signature(two, False)
    worse = [{"check": "swap", "status": "warn", "detail": "1 MiB in use"}]
    assert node_health._signature(one, False) != node_health._signature(worse, False)
    assert node_health._signature(one, False) != node_health._signature(one, True)


def test_a_peer_with_no_address_does_not_alias_the_control_node():
    from types import SimpleNamespace

    control = SimpleNamespace(id="c", is_control_plane=True, address="")
    nameless = SimpleNamespace(id="p1", is_control_plane=False, address="")
    assert node_health._node_key_of(control) == ""
    assert node_health._node_key_of(nameless) not in (
        "",
        node_health._node_key_of(control),
    )
    # Two address-less peers are two nodes.
    other = SimpleNamespace(id="p2", is_control_plane=False, address=" ")
    assert node_health._node_key_of(other) != node_health._node_key_of(nameless)


def test_no_checks_is_not_a_node_that_failed_to_answer(monkeypatch):
    from types import SimpleNamespace

    from spark_pulse.agent import doctor

    monkeypatch.setattr(doctor, "light_checks", lambda base: [])
    monkeypatch.setattr(node_health, "_context_of", lambda rec: (object(), ""))

    def never(_node):
        raise AssertionError("an empty question must not be sent")

    record = SimpleNamespace(id="a", is_control_plane=False, address="10.0.0.1")
    checks, request, _base, reads = node_health._ask(record, never)
    assert checks == [] and request.checks == [] and reads == {}


def test_a_single_node_payload_reads_its_own_row_not_the_whole_table(monkeypatch):
    from types import SimpleNamespace

    from spark_pulse import tools
    from spark_pulse.routers import nodes as nodes_router

    node_health._write(
        "a",
        findings=[{"check": "x", "status": "warn", "detail": "d"}],
        readings={},
        checked_at=1.0,
        stale=False,
        reason="",
        now=1.0,
    )

    def never():
        raise AssertionError("the whole table was read for one node")

    monkeypatch.setattr(node_health, "all_health", never)
    monkeypatch.setattr(tools.node_registry, "is_inert_control", lambda n: True)
    node = SimpleNamespace(id="a", to_dict=lambda: {"id": "a"})
    assert nodes_router._node_payload(node)["health"] == "warn"
    assert (
        nodes_router._node_payload(SimpleNamespace(id="b", to_dict=lambda: {}))[
            "health"
        ]
        == ""
    )
    # The listing passes the rows it already holds.
    rows = {"a": {"findings": [], "stale": False}}
    assert nodes_router._node_payload(node, rows)["health"] == "ok"


def test_two_threads_asking_for_one_simulated_address_get_one_node():
    from concurrent.futures import ThreadPoolExecutor

    from spark_pulse.mock import node_diagnosis

    with ThreadPoolExecutor(8) as pool:
        got = list(
            pool.map(lambda _: node_diagnosis.simulated_node("10.9.9.9"), range(16))
        )
    assert len({id(n) for n in got}) == 1


def test_every_simulated_node_agrees_with_its_fabric_registry_record():
    from spark_pulse.agent.doctor_checks import CheckContext, FabricRecord, Reads, Row
    from spark_pulse.agent.doctor_checks.fabric import evaluate_registry
    from spark_pulse.mock import node_diagnosis, node_registry

    for address in node_registry._FABRIC:
        node = node_diagnosis.simulated_node(address)
        reads = node_diagnosis._Reads(
            node, node_diagnosis._SIMULATED_USER, node_diagnosis.DiagnoseRequest()
        )
        rows = tuple(
            Row(f.subject, f.kind, dict(f.readings))
            for f in reads.fabric()
            if f.kind == "port"
        )
        record = next(r for r in node_registry._seed_all() if r.address == address)
        ctx = CheckContext(
            fabric=FabricRecord(
                record.ethernet_interface,
                tuple(record.infiniband_interfaces),
                tuple(a.partition("/")[0] for a in record.fabric_addresses),
                (),
            )
        )
        found = evaluate_registry(Reads(values={}, rows=rows), ctx)
        assert found is not None and found.status == "ok", (address, found)


def test_the_signature_still_changes_for_a_different_xid_or_drive_but_not_for_swap_noise():
    def sig(check, detail, status="warn"):
        return node_health._signature(
            [{"check": check, "status": status, "detail": detail}], False
        )

    # Figures that move on their own do not publish.
    assert sig("swap", "the node is swapping: 4100 pages in, 20 out") == sig(
        "swap", "the node is swapping: 9000 pages in, 31 out"
    )
    assert sig("gpu-xid", "Xid 79 x1 (newest 2026-12-08 10:00 UTC)") == sig(
        "gpu-xid", "Xid 79 x1 (newest 2026-12-08 11:30 UTC)"
    )
    # Every code in an Xid list is kept: a new one publishes.
    assert sig("gpu-xid", "Xid 79, 94 in the last 24 h") != sig(
        "gpu-xid", "Xid 79, 94, 95 in the last 24 h"
    )
    assert sig("gpu-xid", "kernel 6.17.0-1021-nvidia") != sig(
        "gpu-xid", "kernel 6.17.0-1032-nvidia"
    )
    # A different Xid code, count or drive does.
    assert sig("gpu-xid", "Xid 79 x1") != sig("gpu-xid", "Xid 13 x1")
    assert sig("gpu-xid", "Xid 79 x1") != sig("gpu-xid", "Xid 79 x2")
    assert sig("nvme-health", "nvme0 is dead") != sig("nvme-health", "nvme1 is dead")
    # So does a changed remedy.
    one = [{"check": "a", "status": "warn", "detail": "d", "remedy": "x"}]
    two = [{"check": "a", "status": "warn", "detail": "d", "remedy": "y"}]
    assert node_health._signature(one, False) != node_health._signature(two, False)
