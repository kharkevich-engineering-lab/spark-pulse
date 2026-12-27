"""What a run's record says about itself, and what is written about it.

Status words are said once (``run_state``), a sync that nothing set reads as
settled, a stop that is waiting says so once, and a pull's progress neither
blocks the transport's loop nor trims the lifecycle off the timeline.
"""

from __future__ import annotations

import importlib
import threading
import time

import pytest

from spark_pulse import tools
from spark_pulse.tools import event_log, reconciler as rc, run_state
from spark_pulse.tools.events import DeploymentEvent, EventType

docker_images = importlib.import_module("spark_pulse.tools.backends.docker.images")


# ── One place for the status words ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "finished", "pulling", "in_flight"),
    [
        ("stopped", True, False, False),
        ("error", True, False, False),
        ("pulling", False, True, True),
        ("starting", False, False, True),
        ("running", False, False, False),
        # Nothing writes it, so it is not a word the helpers know.
        ("pending", False, False, False),
    ],
)
def test_the_status_helpers(status, finished, pulling, in_flight):
    record = {"status": status}
    assert run_state.is_finished(record) is finished
    assert run_state.is_pulling(record) is pulling
    assert run_state.is_in_flight(record) is in_flight


def test_mid_creation_is_pulling_or_starting_before_the_last_rank_launched():
    assert run_state.is_mid_creation({"status": "pulling"})
    assert run_state.is_mid_creation({"status": "starting"})
    assert not run_state.is_mid_creation(
        {"status": "starting", "started_at": "2026-01-01T00:00:00+00:00"}
    )
    assert not run_state.is_mid_creation({"status": "running"})


def test_a_finished_run_holds_resources_only_while_a_rank_is_outstanding():
    assert run_state.holds_resources({"status": "running"})
    assert run_state.holds_resources({"status": "pulling"})
    assert not run_state.holds_resources({"status": "stopped"})
    assert not run_state.holds_resources({"status": "error", "orphans": []})
    assert run_state.holds_resources({"status": "stopped", "orphans": [{"rank": 1}]})


# ── sync is always said; the liveness loop's last look is visible ────────────


def _record(**fields):
    base = {
        "id": "d1",
        "name": "t",
        "recipe_id": "qwen3-8b",
        "runtime": "native",
        "status": "running",
        "container_name": "spark-pulse-d1-r0-g1",
    }
    base.update(fields)
    tools.deployment_records.upsert(base)


def test_a_healthy_run_serves_sync_in_sync_not_null():
    _record()
    served = tools.deploy_dispatch.list_deployments()[0]
    assert served["sync"] == "in_sync"


def test_the_api_says_when_liveness_last_looked(monkeypatch):
    _record()
    monkeypatch.setattr(rc, "_liveness_seen", {})
    monkeypatch.setattr(
        tools.deploy_dispatch,
        "check_liveness",
        lambda _id: {"verdict": "alive", "reason": ""},
    )
    # The simulated listing settles a record whose container it cannot find;
    # a stopped one is left as it is, and still says when it was last asked.
    tools.deployment_records.update("d1", status="stopped")
    assert tools.deploy_dispatch.list_deployments()[0]["liveness_checked_at"] is None

    rc._liveness_seen["d1"] = time.time()

    assert tools.deploy_dispatch.list_deployments()[0]["liveness_checked_at"]


def test_a_liveness_pass_records_that_it_looked(monkeypatch):
    _record()
    monkeypatch.setattr(rc, "_liveness_seen", {})
    monkeypatch.setattr(
        tools.deploy_dispatch,
        "check_liveness",
        lambda _id: {"verdict": "alive", "reason": ""},
    )

    rc.Reconciler().check_liveness()

    assert rc.liveness_checked_at("d1")


def test_what_a_resumed_wait_reads_back_is_not_part_of_the_api(monkeypatch):
    _record()
    tools.deployment_records.update(
        "d1", resume={"artifact": None, "keep_after_start": [], "ready_timeout": 9}
    )
    # Importing the real module rebinds the package attribute: put it back.
    monkeypatch.setattr(tools, "deploy_dispatch", tools.deploy_dispatch)
    real = importlib.import_module("spark_pulse.tools.deploy_dispatch")
    served = real._with_serves(tools.deployment_records.get("d1"))
    assert "resume" not in served
    assert tools.deployment_records.get("d1")["resume"]


def test_a_status_read_that_confirms_something_is_given_longer():
    from spark_pulse.tools import node_service

    assert node_service.status_timeout() == node_service.STATUS_PROBE_TIMEOUT
    with node_service.confirming_reads():
        assert node_service.status_timeout() == node_service.CONFIRM_PROBE_TIMEOUT
    assert node_service.status_timeout() == node_service.STATUS_PROBE_TIMEOUT
    assert node_service.CONFIRM_PROBE_TIMEOUT > node_service.LIST_PROBE_TIMEOUT


def test_the_reads_that_decide_a_container_is_gone_are_the_patient_ones():
    from spark_pulse.tools import node_service

    lifecycle = importlib.import_module("spark_pulse.tools.backends.docker.lifecycle")
    seen: list[float] = []

    class _Node:
        def get_container_status(self, _name):
            seen.append(node_service.status_timeout())
            return {"status": "missing", "running": False}

    entry = {"node": "n", "container_name": "c", "rank": 0}
    assert lifecycle._rank_confirmed_gone(lambda _n: _Node(), entry)
    assert lifecycle._confirm_gone(_Node(), "c", timeout=0.1, interval=0.01)
    assert seen and set(seen) == {node_service.CONFIRM_PROBE_TIMEOUT}

    seen.clear()
    _Node().get_container_status("c")
    assert seen == [node_service.STATUS_PROBE_TIMEOUT]


def test_a_pass_that_prunes_while_late_workers_insert_does_not_raise(monkeypatch):
    """The worker of an earlier pass records its look after the pass moved on."""
    import threading

    seen: dict = {}
    monkeypatch.setattr(rc, "_liveness_seen", seen)
    stop = threading.Event()
    failures: list[BaseException] = []

    def _late_workers():
        n = 0
        while not stop.is_set():
            n += 1
            seen[f"late-{n}"] = time.time()

    def _passes():
        try:
            for _ in range(300):
                rc.Reconciler().check_liveness()
        except BaseException as exc:  # noqa: BLE001
            failures.append(exc)

    worker = threading.Thread(target=_late_workers, daemon=True)
    worker.start()
    try:
        _passes()
    finally:
        stop.set()
        worker.join(2)

    assert failures == []


# ── A stop that is waiting says so once ──────────────────────────────────────


def test_marking_the_same_thing_again_is_silent():
    _record()
    published: list[str] = []
    import unittest.mock as mock

    with mock.patch.object(rc, "_publish", lambda *a: published.append(a[2])):
        rc.mark("d1", "in_progress", "waiting for a rank", "stop")
        rc.mark("d1", "in_progress", "waiting for a rank", "stop")
        rc.mark("d1", "in_progress", "waiting for a rank", "stop")
        rc.mark("d1", "in_progress", "waiting on a node", "stop")

    assert published == ["waiting for a rank", "waiting on a node"]


# ── Pull progress and the timeline ───────────────────────────────────────────


def _event(kind, message, resource="r1"):
    return DeploymentEvent(
        event_type=kind, resource=resource, resource_type="deployment", message=message
    )


def test_a_pull_that_reports_a_thousand_times_keeps_the_lifecycle(monkeypatch):
    monkeypatch.setattr(event_log, "MAX_PER_RESOURCE", 8)
    event_log.record(_event(EventType.DEPLOYMENT_STARTED, "planned"))
    event_log.record(_event(EventType.IMAGE_PULL_STARTED, "pulling"))
    for i in range(30):
        event_log.record(_event(EventType.IMAGE_PULL_PROGRESS, f"layer {i}"))
    event_log.record(_event(EventType.IMAGE_PULL_COMPLETED, "pulled"))

    kept = [e["message"] for e in event_log.history("r1", limit=50)["events"]]

    assert len(kept) == 8
    assert {"planned", "pulling", "pulled"} <= set(kept)
    assert "layer 29" in kept and "layer 0" not in kept


# ── Pull progress is written off the transport's loop, in order ──────────────


def test_progress_is_written_on_its_own_thread_and_in_order():
    seen: list[tuple[int, str]] = []
    writer = docker_images._ProgressWriter(
        lambda snap: (
            time.sleep(0.01),
            seen.append((snap["n"], threading.current_thread().name)),
        ),
        name="pull-progress-test",
    )
    caller = threading.current_thread().name
    for n in range(10):
        writer.put({"n": n})
    writer.close()

    assert [n for n, _ in seen] == list(range(10))
    assert {name for _, name in seen} == {"pull-progress-test"} != {caller}


def test_the_caller_never_waits_on_a_slow_write():
    release = threading.Event()
    writer = docker_images._ProgressWriter(
        lambda snap: release.wait(5), name="pull-progress-slow"
    )
    started = time.monotonic()
    for n in range(500):
        writer.put({"n": n})
    assert time.monotonic() - started < 1.0
    release.set()
    writer.close()
