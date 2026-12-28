"""A scheduled deploy keeps waiting for a download that outlived a restart, and
finished history does not pile up."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.tools import hub_cache, scheduled_deploys

RECIPE = "bundled/qwen2.5-0.5b-instruct"
ABSENT = "nobody/never-downloaded"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(scheduled_deploys, "FOLLOW_POLL_SECONDS", 0.01)
    deployed: list[str] = []
    monkeypatch.setattr(
        scheduled_deploys, "_deploy", lambda entry: deployed.append(entry["id"])
    )
    yield deployed
    for _ in range(200):
        if not scheduled_deploys._following:
            break
        time.sleep(0.01)


def _entry(*jobs, nodes=("n1",)):
    targets = {job: {"model": ABSENT, "node": node} for job, node in zip(jobs, nodes)}
    return scheduled_deploys.schedule(
        model=ABSENT,
        download_job_id=jobs[0],
        download_job_ids=list(jobs),
        request={"recipe_id": RECIPE, "model": ABSENT},
        job_targets=targets,
    )


def _until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.01)
    return False


def test_a_download_still_running_on_its_node_is_followed_not_failed(
    monkeypatch, quick
):
    answers = iter([(False, 10, 0), (False, 20, 0), (True, 100, 0)])
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: next(answers)
    )
    entry = _entry("gone-1")

    assert scheduled_deploys.reconcile() == 0
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"

    assert _until(lambda: quick == [entry["id"]])
    assert scheduled_deploys.states_of(scheduled_deploys.get(entry["id"])) == {
        "gone-1": "completed"
    }


def test_every_node_of_a_run_must_have_it_before_the_run_deploys(monkeypatch, quick):
    arrived = {"n1": True, "n2": False}
    monkeypatch.setattr(
        scheduled_deploys,
        "_node_progress",
        lambda target: (arrived[target["node"]], 5, 0),
    )
    entry = _entry("a", "b", nodes=("n1", "n2"))
    scheduled_deploys.reconcile()

    assert _until(
        lambda: scheduled_deploys.states_of(scheduled_deploys.get(entry["id"]))
        == {"a": "completed"}
    )
    time.sleep(0.1)
    assert quick == []

    arrived["n2"] = True
    assert _until(lambda: quick == [entry["id"]])


@pytest.mark.parametrize(
    "answer",
    [(False, None, None), (False, 50, None)],
    ids=["node-not-asked", "agent-too-old-to-say"],
)
def test_unknown_is_not_stalled_and_never_fails_on_time_alone(
    monkeypatch, quick, answer
):
    monkeypatch.setattr(scheduled_deploys, "FOLLOW_STALL_SECONDS", 0.2)
    monkeypatch.setattr(scheduled_deploys, "_node_progress", lambda target: answer)
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()

    time.sleep(0.6)
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"
    assert quick == []
    scheduled_deploys.cancel(entry["id"], cancel_download=False)


def test_a_download_that_adds_nothing_is_failed_after_the_stall_window(
    monkeypatch, quick
):
    monkeypatch.setattr(scheduled_deploys, "FOLLOW_STALL_SECONDS", 0.2)
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, 50, 4)
    )
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()

    assert _until(lambda: scheduled_deploys.get(entry["id"])["status"] == "failed")
    assert quick == []
    assert "no byte" in scheduled_deploys.get(entry["id"])["error"]


def test_one_large_file_that_grows_but_does_not_finish_is_not_stalled(
    monkeypatch, quick
):
    """100 GB at 12 MB/s is two hours with no finished file and bytes moving
    the whole time: finished bytes stay at 0, the partial file grows."""
    monkeypatch.setattr(scheduled_deploys, "FOLLOW_STALL_SECONDS", 0.3)
    growing = iter(range(1, 10_000))
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, 0, next(growing))
    )
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()

    time.sleep(0.8)
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"
    scheduled_deploys.cancel(entry["id"], cancel_download=False)


def test_a_lease_lost_while_asking_leaves_the_entry_waiting(monkeypatch, quick):
    from spark_pulse.tools import leadership

    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (True, 100, 0)
    )
    monkeypatch.setattr(leadership, "is_leader", lambda: False)
    entry = _entry("gone-1")
    assert scheduled_deploys.follow(entry["id"])

    assert _until(lambda: entry["id"] not in scheduled_deploys._following)
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"
    assert scheduled_deploys.states_of(scheduled_deploys.get(entry["id"])) == {}
    assert quick == []


def test_a_write_refused_for_a_lost_lease_does_not_fail_the_entry(monkeypatch, quick):
    from spark_pulse.agent.leadership import NotLeader

    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (True, 100, 0)
    )

    def refused(*a, **k):
        raise NotLeader("not the leader")

    monkeypatch.setattr(scheduled_deploys, "record_job_state", refused)
    entry = _entry("gone-1")
    assert scheduled_deploys.follow(entry["id"])

    assert _until(lambda: entry["id"] not in scheduled_deploys._following)
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"


def test_progress_keeps_it_waiting_past_the_stall_window(monkeypatch, quick):
    monkeypatch.setattr(scheduled_deploys, "FOLLOW_STALL_SECONDS", 0.3)
    size = iter(range(1, 10_000))
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, next(size), 0)
    )
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()

    time.sleep(0.8)
    assert scheduled_deploys.get(entry["id"])["status"] == "waiting"
    scheduled_deploys.cancel(entry["id"], cancel_download=False)


def test_cancelling_ends_the_watch(monkeypatch, quick):
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, 1, 0)
    )
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()
    assert _until(lambda: entry["id"] in scheduled_deploys._following)

    scheduled_deploys.cancel(entry["id"], cancel_download=False)

    assert _until(lambda: entry["id"] not in scheduled_deploys._following)
    assert scheduled_deploys.get(entry["id"])["status"] == "cancelled"
    assert quick == []


def test_a_second_reconcile_does_not_start_a_second_watcher(monkeypatch, quick):
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, 1, 0)
    )
    entry = _entry("gone-1")
    scheduled_deploys.reconcile()
    scheduled_deploys.reconcile()

    watchers = [
        t for t in threading.enumerate() if t.name == f"scheduled-follow-{entry['id']}"
    ]
    assert len(watchers) == 1
    scheduled_deploys.cancel(entry["id"], cancel_download=False)


def test_a_job_with_no_recorded_node_is_failed_as_before():
    entry = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="gone", request={"recipe_id": RECIPE}
    )

    assert scheduled_deploys.reconcile() == 1
    assert scheduled_deploys.get(entry["id"])["status"] == "failed"


def test_a_failed_job_is_not_followed(monkeypatch):
    monkeypatch.setattr(
        scheduled_deploys, "_node_progress", lambda target: (False, 1, 0)
    )
    entry = _entry("a", "b", nodes=("n1", "n2"))
    scheduled_deploys.record_job_state(entry["id"], "a", "failed")

    assert scheduled_deploys.reconcile() == 1
    assert scheduled_deploys.get(entry["id"])["status"] == "failed"
    assert not scheduled_deploys._following


# ── What a node says ─────────────────────────────────────────────────────────


def test_a_node_that_verifies_is_done_and_one_that_is_partial_shows_its_bytes(
    monkeypatch,
):
    node = SimpleNamespace(id="n1", address="10.0.0.5")
    monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [node])
    rows = {
        "state": hub_cache.STATE_PARTIAL,
        "bytes_present": 7,
        "incomplete_bytes": 3,
    }
    asked = []

    def presence(model, nodes, **kwargs):
        asked.append((model, nodes))
        return {"nodes": [dict(rows)]}

    monkeypatch.setattr(tools.models, "presence", presence)
    target = {"model": ABSENT, "node": "n1"}

    assert scheduled_deploys._node_progress(target) == (False, 7, 3)
    rows["state"] = hub_cache.STATE_VERIFIED
    assert scheduled_deploys._node_progress(target) == (True, 7, 3)
    rows.pop("incomplete_bytes")
    assert scheduled_deploys._node_progress(target) == (True, 7, None)
    assert asked[0] == (ABSENT, ["10.0.0.5"])


def test_a_node_that_is_not_registered_or_will_not_answer_is_unknown(monkeypatch):
    monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [])
    assert scheduled_deploys._node_progress({"model": ABSENT, "node": "n1"}) == (
        False,
        None,
        None,
    )
    node = SimpleNamespace(id="n1", address="10.0.0.5")
    monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [node])

    def boom(*a, **k):
        raise RuntimeError("no route")

    monkeypatch.setattr(tools.models, "presence", boom)
    assert scheduled_deploys._node_progress({"model": ABSENT, "node": "n1"}) == (
        False,
        None,
        None,
    )


# ── Finished history is kept for a time ──────────────────────────────────────


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def test_old_settled_entries_are_dropped_and_waiting_ones_never(monkeypatch):
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 7)
    old = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="o", request={"recipe_id": RECIPE}
    )
    recent = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="r", request={"recipe_id": RECIPE}
    )
    waiting = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="w", request={"recipe_id": RECIPE}
    )
    odd = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="x", request={"recipe_id": RECIPE}
    )
    scheduled_deploys._finish(old["id"], "failed")
    scheduled_deploys._finish(recent["id"], "done")
    scheduled_deploys._finish(odd["id"], "done")
    _set_finished(old["id"], _ago(8))
    _set_finished(recent["id"], _ago(1))
    _set_finished(odd["id"], "not a time")

    assert scheduled_deploys.purge_expired() == 1

    assert scheduled_deploys.get(old["id"]) is None
    for kept in (recent, waiting, odd):
        assert scheduled_deploys.get(kept["id"]) is not None


def test_a_listing_and_a_new_schedule_do_the_purge(monkeypatch):
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 7)
    old = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="o", request={"recipe_id": RECIPE}
    )
    scheduled_deploys._finish(old["id"], "done")
    _set_finished(old["id"], _ago(30))

    assert old["id"] not in [e["id"] for e in scheduled_deploys.listing()]


def test_retention_of_zero_keeps_everything(monkeypatch):
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 0)
    old = scheduled_deploys.schedule(
        model=ABSENT, download_job_id="o", request={"recipe_id": RECIPE}
    )
    scheduled_deploys._finish(old["id"], "done")
    _set_finished(old["id"], _ago(900))

    assert scheduled_deploys.purge_expired() == 0
    assert scheduled_deploys.get(old["id"]) is not None


def _set_finished(entry_id, when):
    from spark_pulse.db import session_scope

    with session_scope() as db:
        row = db.get(scheduled_deploys.ScheduledDeploy, entry_id)
        row.finished_at = when


def test_old_finished_downloads_are_forgotten_by_the_real_registry(monkeypatch):
    import spark_pulse.tools.models as real

    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 7)
    jobs = {
        "old": {"status": "completed", "finished_at": _ago(8)},
        "new": {"status": "failed", "finished_at": _ago(1)},
        "running": {"status": "running", "finished_at": None},
        "odd": {"status": "completed", "finished_at": "garbage"},
        "naive": {
            "status": "cancelled",
            "finished_at": (datetime.now(timezone.utc) - timedelta(days=9))
            .replace(tzinfo=None)
            .isoformat(),
        },
    }
    monkeypatch.setattr(real, "_jobs", jobs)
    real._notified.update({"old", "naive"})

    assert real.prune_finished_downloads() == 2

    assert sorted(jobs) == ["new", "odd", "running"]
    assert "old" not in real._notified


def test_retention_of_zero_keeps_every_download(monkeypatch):
    import spark_pulse.tools.models as real

    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 0)
    jobs = {"old": {"status": "completed", "finished_at": _ago(900)}}
    monkeypatch.setattr(real, "_jobs", jobs)

    assert real.prune_finished_downloads() == 0
    assert list(jobs) == ["old"]


def test_listing_and_starting_a_download_prune(monkeypatch):
    import spark_pulse.tools.models as real

    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "job_retention_days", 7)
    jobs = {"old": {"status": "completed", "finished_at": _ago(8), "created_at": "x"}}
    monkeypatch.setattr(real, "_jobs", jobs)

    assert real.list_downloads() == []
    assert jobs == {}


def test_an_agent_that_does_not_report_the_partial_file_is_unknown_not_zero():
    from spark_pulse.agent import agent_pb2 as pb
    import importlib
    import sys

    importlib.import_module("spark_pulse.tools.models")
    models = sys.modules["spark_pulse.tools.models"]

    assert models._in_flight_of(pb.SnapshotListing()) is None
    assert models._in_flight_of(pb.SnapshotListing(incomplete_bytes=0)) == 0
    assert models._in_flight_of(pb.SnapshotListing(incomplete_bytes=9)) == 9
    assert models._in_flight_of(object()) is None
