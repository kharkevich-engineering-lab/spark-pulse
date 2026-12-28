"""A node's memory guard stopped one of a run's containers (stop mode).

The agent acts on one container. The control plane settles the run: ``error``
with what the guard saw, every rank torn down, nothing restarting it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from spark_pulse import tools
from spark_pulse.tools import node_events
from spark_pulse.tools.backends.docker import lifecycle, state

DETAIL = {
    "signal": "SIGTERM",
    "outcome": "sent",
    "why": "short_held",
    "container": "a" * 64,
    "container_name": "run-d1-rank0",
    "deployment": "d1",
    "held_bytes": str(60 * 2**30),
    "total_bytes": str(128 * 2**30),
    "floor_bytes": str(3 * 2**30),
    "avail_bytes": str(2 * 2**30),
    "loading": "true",
}


#: The container of rank zero of the run the tests make.
C = "run-d1-rank0"


def _run(status="running", ranks=2, params=None, error_message=None):
    record = {
        "id": "d1",
        "recipe_id": "r",
        "name": "r",
        "status": status,
        "created_at": state._now(),
        "params": params or {"gpu_memory_utilization": 0.9},
        "nodes": [f"10.0.0.{i}" for i in range(ranks)],
        "ranks": [
            {"rank": i, "node": f"10.0.0.{i}", "container_name": f"run-d1-rank{i}"}
            for i in range(ranks)
        ],
        "orphans": [],
    }
    if error_message:
        record["error_message"] = error_message
    with tools.deployment_records.transaction():
        state._save_records([*state._load_records(), record])
    return record


@pytest.fixture
def teardown(monkeypatch):
    seen = MagicMock(return_value=[])
    monkeypatch.setattr(lifecycle, "_teardown_entries", seen)
    return seen


def test_the_run_goes_to_error_with_the_guards_words_and_every_rank_comes_down(
    teardown,
):
    _run()
    verdict = lifecycle.guard_stopped("d1", "The memory guard stopped it.", container=C)
    assert verdict["verdict"] == lifecycle.DEAD
    record = state.get_deployment("d1")
    assert record["status"] == "error"
    assert "memory guard" in record["error_message"]
    entries = teardown.call_args.args[1]
    assert [e["rank"] for e in entries] == [0, 1]


@pytest.mark.parametrize("status", ["stopped", "error", "stopping"])
def test_a_run_already_settled_is_left_alone(teardown, status):
    _run(status=status)
    assert lifecycle.guard_stopped("d1", "x", container=C)["verdict"] == lifecycle.SKIP
    teardown.assert_not_called()


def test_a_run_that_is_gone_is_skipped(teardown):
    assert (
        lifecycle.guard_stopped("nope", "x", container=C)["verdict"] == lifecycle.SKIP
    )


def test_a_later_kill_adds_to_the_record_once(teardown):
    _run()
    lifecycle.guard_stopped("d1", "The memory guard stopped it.", container=C)
    lifecycle.guard_stopped("d1", "It was then killed.", killed=True, container=C)
    lifecycle.guard_stopped("d1", "It was then killed.", killed=True, container=C)
    message = state.get_deployment("d1")["error_message"]
    assert message.count("It was then killed.") == 1


def test_an_event_for_a_container_the_run_no_longer_has_changes_nothing(teardown):
    # The run was replaced (a new generation names new containers): an event
    # that arrives late names one that is gone, and the new run is not touched.
    _run()
    for name in ("run-d1-rank0-old", "", "someone-elses"):
        assert (
            lifecycle.guard_stopped("d1", "x", container=name)["verdict"]
            == lifecycle.SKIP
        )
    teardown.assert_not_called()
    assert state.get_deployment("d1")["status"] == "running"


def test_a_repeated_stop_event_settles_once_and_a_kill_needs_the_same_container(
    teardown,
):
    _run()
    first = lifecycle.guard_stopped("d1", "stopped", container=C)
    again = lifecycle.guard_stopped("d1", "stopped", container=C)
    assert (first["verdict"], again["verdict"]) == (lifecycle.DEAD, lifecycle.SKIP)
    # A kill for the other rank's container is not for the one that was asked.
    other = lifecycle.guard_stopped(
        "d1", "It was killed.", killed=True, container="run-d1-rank1"
    )
    assert other["verdict"] == lifecycle.SKIP
    assert "killed" not in state.get_deployment("d1")["error_message"]


def test_a_kill_for_a_run_the_guard_never_settled_changes_nothing(teardown):
    _run()
    assert (
        lifecycle.guard_stopped("d1", "killed", killed=True, container=C)["verdict"]
        == lifecycle.SKIP
    )
    assert state.get_deployment("d1")["status"] == "running"


def test_nothing_restarts_a_run_in_error(teardown, monkeypatch):
    _run()
    lifecycle.guard_stopped("d1", "The memory guard stopped it.", container=C)
    started = MagicMock()
    monkeypatch.setattr(tools.deploy_dispatch, "create_deployment", started)
    monkeypatch.setattr(
        tools.deploy_dispatch, "start_deployment", started, raising=False
    )
    from spark_pulse.tools import reconciler

    rec = reconciler.Reconciler()
    rec.check_liveness()
    rec.reconcile() if hasattr(rec, "reconcile") else None
    started.assert_not_called()
    assert state.get_deployment("d1")["status"] == "error"


def test_the_message_names_what_was_seen_what_it_held_and_what_to_change():
    text = node_events.guard_stop_message(
        "spark-01", DETAIL, {"gpu_memory_utilization": 0.9}
    )
    assert "spark-01" in text
    assert "60.0 GiB" in text and "2.0 GiB left of 128.0 GiB" in text
    assert "still loading" in text
    assert "Lower gpu_memory_utilization to 0.8" in text


def test_a_run_without_that_setting_is_told_plainly():
    text = node_events.guard_stop_message("spark-01", DETAIL, {})
    assert "gpu_memory_utilization" not in text
    assert "Give it less memory" in text


def test_a_fast_fall_and_pressure_are_said():
    text = node_events.guard_stop_message(
        "n", {**DETAIL, "why": "falling_fast", "psi_full_avg10": "62.0"}, None
    )
    assert "falling fast" in text and "62.0%" in text


def _row(kind="mem.guard_stop", detail=None, run_id="d1"):
    return SimpleNamespace(
        kind=kind,
        run_id=run_id,
        comm="",
        pid=0,
        container_id="a" * 64,
        severity=3,
        time_unix_ms=1,
        detail=json.dumps(detail or DETAIL),
    )


def _spy(monkeypatch):
    monkeypatch.setattr(node_events, "_spawn", lambda fn, *a: fn(*a))
    spy = MagicMock(return_value={"verdict": "dead"})
    monkeypatch.setattr(tools.deploy_dispatch, "guard_stopped", spy)
    monkeypatch.setattr(tools.native_runtime, "publish_event", MagicMock())
    return spy


def test_a_stop_event_for_a_run_settles_it(monkeypatch):
    spy = _spy(monkeypatch)
    node_events._publish_for_runs("spark-01", [_row()])
    run_id, message = spy.call_args.args
    assert run_id == "d1" and "spark-01" in message
    assert spy.call_args.kwargs == {"killed": False, "container": "run-d1-rank0"}


def test_a_kill_event_says_why_it_was_killed(monkeypatch, teardown):
    _run(status="error", error_message="The memory guard on n stopped this run.")
    spy = _spy(monkeypatch)
    node_events._publish_for_runs(
        "n",
        [
            _row(
                "mem.guard_kill",
                {
                    **DETAIL,
                    "signal": "SIGKILL",
                    "why": "under_half_gib",
                    "outcome": "exited",
                },
            )
        ],
    )
    assert spy.call_args.kwargs == {"killed": True, "container": "run-d1-rank0"}
    assert "less than 0.5 GiB" in spy.call_args.args[1]


def test_a_kill_settles_a_run_whose_sigterm_could_not_be_written(monkeypatch, teardown):
    # The SIGTERM event said write_failed, so nothing settled the run; the kill
    # that follows is the first word the control plane has, and it settles it
    # with the whole account.
    _run()
    spy = _spy(monkeypatch)
    node_events._publish_for_runs(
        "n",
        [
            _row(
                "mem.guard_kill",
                {
                    **DETAIL,
                    "signal": "SIGKILL",
                    "why": "did_not_exit",
                    "outcome": "exited",
                },
            )
        ],
    )
    assert spy.call_args.kwargs == {"killed": False, "container": "run-d1-rank0"}
    text = spy.call_args.args[1]
    assert "could not be asked to exit" in text and "it exited" in text
    assert "held 60.0 GiB" in text.replace("held\n", "held ")


def test_a_run_without_the_install_label_is_not_drift_and_is_not_restarted():
    # The label is written by the agent when it creates the container. The
    # control plane reads a container's metadata without it, so a run started
    # before the label existed reads exactly like one started after: no
    # drift, nothing to restart.
    from spark_pulse.tools.docker import ContainerMetadata

    meta = ContainerMetadata(deployment="d1", recipe="r", image="i", generation=2)
    labels = meta.to_labels()
    with_label = {**labels, "spark-pulse.install": "some-install"}
    assert "spark-pulse.install" not in labels
    assert ContainerMetadata.from_labels(with_label) == ContainerMetadata.from_labels(
        labels
    )


def test_an_event_without_a_container_name_is_an_event_and_nothing_more(monkeypatch):
    spy = _spy(monkeypatch)
    detail = {k: v for k, v in DETAIL.items() if k != "container_name"}
    node_events._publish_for_runs("n", [_row(detail=detail)])
    spy.assert_not_called()


def test_a_kill_is_told_only_once_the_guard_has_seen_what_became_of_it(monkeypatch):
    spy = _spy(monkeypatch)
    base = {**DETAIL, "signal": "SIGKILL", "why": "did_not_exit"}
    node_events._publish_for_runs(
        "n", [_row("mem.guard_kill", {**base, "outcome": "sent"})]
    )
    spy.assert_not_called()
    node_events._publish_for_runs(
        "n", [_row("mem.guard_kill", {**base, "outcome": "not_exited"})]
    )
    assert "still there" in spy.call_args.args[1]


@pytest.mark.parametrize("outcome", ["no_target", "write_failed"])
def test_a_guard_that_found_nothing_of_ours_settles_nothing(monkeypatch, outcome):
    spy = _spy(monkeypatch)
    node_events._publish_for_runs(
        "n", [_row(detail={**DETAIL, "outcome": outcome}, run_id="")]
    )
    spy.assert_not_called()
