"""The thread that makes a recorded intent true.

A delete used to tear every rank down on the request's own thread: head first,
one node at a time, and on a node that had stopped answering, for as long as
the transport waits. The decision was made the moment the request arrived —
what the browser held a spinner over was somebody else's timeout.

So the request records the intent and the reconciler converges. What these
tests hold is the part that makes that safe rather than merely fast:

* a record is never dropped while a rank might still be holding its ports;
* a node that cannot be asked leaves the record alone and says so, rather than
  having a state inferred from its silence;
* the loop survives a sweep that raises, because a background thread that dies
  on one bad record stops converging every other one.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from spark_pulse import tools
from spark_pulse.tools import reconciler as rc


@pytest.fixture
def records(tmp_path):
    """A private record store, and no process-wide reconciler running."""
    rc.stop_reconciler()
    yield
    rc.stop_reconciler()


def _record(**fields):
    """Write one deployment record straight to the store."""
    base = {
        "id": "d1",
        "name": "test",
        "recipe_id": "qwen3-8b",
        "runtime": "native",
        "status": "running",
        "container_name": "spark-pulse-d1-r0-g1",
    }
    base.update(fields)
    tools.deployment_records.upsert(base)
    return base


# ── The two states, kept apart ───────────────────────────────────────────────


class TestSyncState:
    def test_a_record_written_before_this_existed_is_settled(self):
        """No `sync` field means whatever was done to it finished inline."""
        assert rc.sync_state({"id": "d1", "status": "running"}) == rc.SYNC_OK

    def test_a_value_nobody_recognises_is_read_as_settled(self):
        """A record from a newer build must not park the sweep on a state this
        one cannot advance."""
        assert rc.sync_state({"id": "d1", "sync": "quantum"}) == rc.SYNC_OK

    @pytest.mark.parametrize("state", rc.SYNC_STATES)
    def test_every_named_state_survives_a_round_trip(self, state, records):
        _record()

        rc.mark("d1", state)

        assert rc.sync_state(tools.deployment_records.get("d1")) == state

    def test_marking_a_state_nobody_defined_is_refused(self, records):
        _record()

        with pytest.raises(ValueError, match="unknown sync state"):
            rc.mark("d1", "half-deleted")

    def test_lifecycle_and_convergence_are_different_questions(self, records):
        """*running · deleting* is a real situation, and a UI that collapses
        the two into one word says "stopped" about a container still holding
        90 GB of VRAM."""
        _record(status="running")

        rc.mark("d1", rc.SYNC_DELETING, "removal requested")

        record = tools.deployment_records.get("d1")
        assert record["status"] == "running"
        assert record["sync"] == "deleting"
        assert record["sync_reason"] == "removal requested"


# ── Converging ───────────────────────────────────────────────────────────────


class TestSweep:
    def test_a_settled_record_is_left_alone(self, records):
        _record()

        assert rc.Reconciler().sweep() == []

    def test_a_deleting_record_is_torn_down_and_dropped(self, records):
        _record()
        rc.mark("d1", rc.SYNC_DELETING)

        touched = rc.Reconciler().sweep()

        assert touched == [{"id": "d1", "deleted": True}]
        assert tools.deployment_records.get("d1") is None

    def test_a_rank_that_could_not_be_confirmed_gone_keeps_the_record(self, records):
        """Dropping it would free that node's ports on inference while a
        container still holds them — the orphan bug the plan warns about."""
        _record()
        rc.mark("d1", rc.SYNC_DELETING)

        with patch.object(
            tools.deploy_dispatch, "delete_deployment", return_value=False
        ):
            rc.Reconciler().sweep()

        record = tools.deployment_records.get("d1")
        assert record is not None
        assert record["sync"] == rc.SYNC_DELETING
        assert "could not be confirmed gone" in record["sync_reason"]

    def test_a_node_that_will_not_answer_is_reported_not_inferred(self, records):
        _record()
        rc.mark("d1", rc.SYNC_DELETING)

        with patch.object(
            tools.deploy_dispatch,
            "delete_deployment",
            side_effect=RuntimeError("node 10.0.0.2 is unreachable"),
        ):
            rc.Reconciler().sweep()

        record = tools.deployment_records.get("d1")
        assert record["sync"] == rc.SYNC_DELETING
        assert "unreachable" in record["sync_reason"]

    def test_the_sweep_keeps_going_after_one_bad_record(self, records):
        """One deployment nobody can converge must not stop the others."""
        _record(id="bad")
        _record(id="good")
        rc.mark("bad", rc.SYNC_DELETING)
        rc.mark("good", rc.SYNC_DELETING)

        calls = []

        def _delete(deployment_id, *_a, **_kw):
            calls.append(deployment_id)
            if deployment_id == "bad":
                raise RuntimeError("no")
            return True

        with patch.object(tools.deploy_dispatch, "delete_deployment", _delete):
            touched = rc.Reconciler().sweep()

        assert sorted(calls) == ["bad", "good"], "the sweep stopped at the first"
        assert {"id": "good", "deleted": True} in touched
        # The one that raised keeps its state and says what it is waiting for,
        # so the next sweep tries again.
        assert tools.deployment_records.get("bad")["sync"] == rc.SYNC_DELETING

    def test_a_stop_ends_the_containers_and_keeps_the_record(self, records):
        """The distinction the router carries: a stop is not a removal.

        The record of a finished run is history an operator reads — which
        ports it held, which ranks came up, why it ended. Converging a stop by
        dropping it would delete the thing they asked to stop.
        """
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS, "stop requested", rc.INTENT_STOP)

        def _stopped(deployment_id):
            # What the real stop does before it answers: the run is stopped. A
            # stop that left it running would be a stopping → running
            # transition, which the state machine refuses (#205).
            return tools.deployment_records.update(deployment_id, status="stopped")

        with patch.object(
            tools.deploy_dispatch, "stop_deployment", side_effect=_stopped
        ) as stop:
            rc.Reconciler().sweep()

        stop.assert_called_once_with("d1")
        record = tools.deployment_records.get("d1")
        assert record is not None
        assert record["sync"] == rc.SYNC_OK
        # And the intent is spent: the next sweep must not stop it again.
        assert record["sync_intent"] == ""

    def test_a_stop_with_orphans_stays_in_progress(self, records):
        """A rank a node could not confirm gone keeps the stop unfinished.

        `stop_deployment` returns the record with an `orphans` list when a
        container could not be confirmed gone. Marking the stop settled then
        would free the deployment's ports while a container may still hold
        them — the orphan bug `_finish_delete` already guards against. The stop
        stays in progress, so the next sweep (and the orphan reaper) retries.
        """
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS, "stop requested", rc.INTENT_STOP)

        with patch.object(
            tools.deploy_dispatch,
            "stop_deployment",
            return_value={
                "id": "d1",
                "orphans": [{"rank": 0, "node": "10.0.0.2"}],
            },
        ):
            rc.Reconciler().sweep()

        record = tools.deployment_records.get("d1")
        assert record["sync"] == rc.SYNC_IN_PROGRESS
        assert record["sync_intent"] == rc.INTENT_STOP
        assert "could not be confirmed gone" in record["sync_reason"]

    def test_a_stop_that_could_not_reach_a_node_keeps_its_intent(self, records):
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS, "stop requested", rc.INTENT_STOP)

        with patch.object(
            tools.deploy_dispatch,
            "stop_deployment",
            side_effect=RuntimeError("node 10.0.0.2 is unreachable"),
        ):
            rc.Reconciler().sweep()

        record = tools.deployment_records.get("d1")
        assert record["sync"] == rc.SYNC_IN_PROGRESS
        assert record["sync_intent"] == rc.INTENT_STOP
        assert "unreachable" in record["sync_reason"]

    def test_a_stop_of_a_record_that_went_away_is_not_an_error(self, records):
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS, "stop requested", rc.INTENT_STOP)

        with patch.object(tools.deploy_dispatch, "stop_deployment", return_value=None):
            touched = rc.Reconciler().sweep()

        assert touched == [{"id": "d1", "deleted": True}]

    def test_an_in_progress_record_settles_once_the_nodes_agree(self, records):
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS)

        rc.Reconciler().sweep()

        assert tools.deployment_records.get("d1")["sync"] == rc.SYNC_OK

    def test_a_record_still_pulling_is_left_to_the_pull_thread(self, records):
        """The download owns that record until it finishes; a second writer
        would race it."""
        _record(status="pulling")
        rc.mark("d1", rc.SYNC_IN_PROGRESS)

        rc.Reconciler().sweep()

        assert tools.deployment_records.get("d1")["sync"] == rc.SYNC_IN_PROGRESS

    def test_a_node_that_cannot_be_asked_leaves_the_record_unknown(self, records):
        _record(status="running")
        rc.mark("d1", rc.SYNC_IN_PROGRESS)

        with patch.object(
            tools.native_runtime,
            "list_deployments",
            side_effect=RuntimeError("no route to host"),
        ):
            rc.Reconciler().sweep()

        record = tools.deployment_records.get("d1")
        assert record["sync"] == rc.SYNC_UNKNOWN
        assert "no route to host" in record["sync_reason"]


# ── The thread ───────────────────────────────────────────────────────────────


class TestTheLoop:
    def test_it_starts_and_stops(self, records):
        reconciler = rc.Reconciler(interval=0.05)

        reconciler.start()
        assert reconciler.running is True
        reconciler.stop()

        assert reconciler.running is False

    def test_starting_twice_runs_one_thread(self, records):
        reconciler = rc.Reconciler(interval=0.05)
        try:
            reconciler.start()
            reconciler.start()

            named = [t for t in threading.enumerate() if t.name == "reconciler"]
            assert len(named) == 1
        finally:
            reconciler.stop()

    def test_a_nudge_sweeps_without_waiting_for_the_tick(self, records):
        """A delete on one healthy node still has to look instant, or the
        asynchronous version feels slower than what it replaced."""
        reconciler = rc.Reconciler(interval=60)
        swept = threading.Event()
        original = reconciler.sweep

        def _sweep():
            result = original()
            swept.set()
            return result

        reconciler.sweep = _sweep  # type: ignore[method-assign]
        try:
            reconciler.start()
            swept.wait(timeout=2)
            swept.clear()

            reconciler.nudge()

            assert swept.wait(timeout=2), "a nudge did not wake the loop"
        finally:
            reconciler.stop()

    def test_a_sweep_that_raises_does_not_kill_the_loop(self, records):
        """A thread that dies on one bad record stops converging every other."""
        reconciler = rc.Reconciler(interval=0.05)
        attempts = []

        def _sweep():
            attempts.append(1)
            raise RuntimeError("boom")

        reconciler.sweep = _sweep  # type: ignore[method-assign]
        try:
            reconciler.start()
            for _ in range(100):
                if len(attempts) >= 2:
                    break
                threading.Event().wait(0.02)

            assert len(attempts) >= 2, "the loop stopped after one failure"
            assert reconciler.running is True
        finally:
            reconciler.stop()

    def test_nudging_when_nothing_runs_is_harmless(self):
        """A CLI process that marks a record has no reconciler; the next
        control plane to start sweeps what it left behind."""
        rc.stop_reconciler()

        rc.nudge()  # must not raise


# ── After readiness (#354) ───────────────────────────────────────────────────


class TestLiveness:
    def test_a_dead_engine_is_the_backends_to_report(self, records):
        _record()

        with patch.object(
            tools.deploy_dispatch,
            "check_liveness",
            return_value={"verdict": "dead", "reason": "gone"},
        ):
            touched = rc.Reconciler().check_liveness()

        assert touched == [{"id": "d1", "error": True}]

    def test_a_node_that_cannot_be_asked_leaves_the_phase_and_says_why(self, records):
        _record()

        with patch.object(
            tools.deploy_dispatch,
            "check_liveness",
            return_value={"verdict": "unknown", "reason": "rank 1 could not be asked"},
        ):
            rc.Reconciler().check_liveness()

        record = tools.deployment_records.get("d1")
        assert record["status"] == "running"
        fields = tools.run_state.phase_fields(record)
        assert fields["phase"] == "running"
        assert fields["phase_verified"] is False
        assert fields["phase_reason"] == "liveness: rank 1 could not be asked"

    def test_the_next_answer_settles_it_again(self, records):
        _record()
        rc.mark("d1", rc.SYNC_UNKNOWN, "liveness: rank 1 could not be asked")

        with patch.object(
            tools.deploy_dispatch,
            "check_liveness",
            return_value={"verdict": "alive", "reason": ""},
        ):
            rc.Reconciler().check_liveness()

        assert tools.deployment_records.get("d1")["sync"] == rc.SYNC_OK

    def test_only_running_runs_are_asked(self, records):
        _record(status="stopped")

        with patch.object(tools.deploy_dispatch, "check_liveness") as asked:
            rc.Reconciler().check_liveness()

        asked.assert_not_called()

    def test_a_slow_node_does_not_hold_up_a_stop(self, records):
        """The pass has a thread of its own: a delete is converged while a
        probe is still waiting on a node."""
        import time

        _record()
        _record(id="d2", status="running")
        rc.mark("d2", rc.SYNC_DELETING)
        entered = threading.Event()
        release = threading.Event()

        def _slow(_id):
            entered.set()
            release.wait(10)
            return {"verdict": "alive", "reason": ""}

        reconciler = rc.Reconciler()
        with patch.object(rc, "LIVENESS_INTERVAL_SECONDS", 0.05):
            with patch.object(tools.deploy_dispatch, "check_liveness", _slow):
                reconciler.start()
                try:
                    assert entered.wait(5), "the liveness pass never started"
                    started = time.monotonic()
                    reconciler.sweep()
                    assert time.monotonic() - started < 2
                    assert tools.deployment_records.get("d2") is None
                finally:
                    release.set()
                    reconciler.stop()

    def test_a_stop_recorded_during_the_pass_is_not_written_over(self, records):
        _record()

        def _meanwhile(_id):
            rc.mark("d1", rc.SYNC_IN_PROGRESS, "stopping", rc.INTENT_STOP)
            return {"verdict": "unknown", "reason": "rank 1 could not be asked"}

        with patch.object(tools.deploy_dispatch, "check_liveness", _meanwhile):
            rc.Reconciler().check_liveness()

        record = tools.deployment_records.get("d1")
        assert record["sync"] == rc.SYNC_IN_PROGRESS
        assert record["sync_intent"] == rc.INTENT_STOP

    def test_a_silent_node_costs_one_write_not_one_per_pass(self, records):
        _record()
        reconciler = rc.Reconciler()

        with patch.object(
            tools.deploy_dispatch,
            "check_liveness",
            return_value={"verdict": "unknown", "reason": "rank 1 could not be asked"},
        ):
            with patch.object(rc, "mark", wraps=rc.mark) as marked:
                for _ in range(10):
                    reconciler.check_liveness()

        assert marked.call_count == 1

    def test_a_healthy_pass_does_not_clear_the_sweepers_unknown(self, records):
        _record()
        rc.mark("d1", rc.SYNC_UNKNOWN, "a node could not be asked: boom")

        with patch.object(
            tools.deploy_dispatch,
            "check_liveness",
            return_value={"verdict": "alive", "reason": ""},
        ):
            rc.Reconciler().check_liveness()

        assert tools.deployment_records.get("d1")["sync"] == rc.SYNC_UNKNOWN

    def test_a_restart_never_revives_a_loop_that_was_stopped(self, records):
        reconciler = rc.Reconciler()
        reconciler.start()
        first = reconciler._stop
        reconciler.stop()
        reconciler.start()
        try:
            assert first.is_set()
            assert reconciler._stop is not first
            assert not reconciler._stop.is_set()
        finally:
            reconciler.stop()

    def test_one_slow_run_does_not_delay_the_rest(self, records):
        import time

        _record()
        _record(id="d2")
        release = threading.Event()
        seen = []

        def _ask(deployment_id):
            seen.append(deployment_id)
            if deployment_id == "d1":
                release.wait(10)
            return {"verdict": "alive", "reason": ""}

        try:
            with patch.object(rc, "LIVENESS_PASS_SECONDS", 0.5):
                with patch.object(tools.deploy_dispatch, "check_liveness", _ask):
                    started = time.monotonic()
                    rc.Reconciler().check_liveness()
                    elapsed = time.monotonic() - started
        finally:
            release.set()

        assert "d2" in seen
        assert elapsed < 3


def test_only_an_agent_that_says_it_lacks_the_op_is_called_old():
    from types import SimpleNamespace
    from unittest.mock import patch

    from spark_pulse.agent import runtime as agent_runtime

    def _hub(capabilities):
        connection = SimpleNamespace(
            facts=SimpleNamespace(capabilities=capabilities, binary_sha256="stale")
        )
        hub = SimpleNamespace(get=lambda _n: connection)
        return SimpleNamespace(hub=hub)

    ask = tools.agent_update.lacks_liveness_probe
    with patch.object(agent_runtime, "current", return_value=_hub([])):
        assert ask("n1") is False  # no list: can't tell, whatever the digest
    with patch.object(agent_runtime, "current", return_value=_hub(["other"])):
        assert ask("n1") is True
    with patch.object(
        agent_runtime, "current", return_value=_hub(["probe_serve_process"])
    ):
        assert ask("n1") is False
