"""Pins, retries and per-entry readiness for model downloads (#287, #313)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.tools import download_target as dt

models = importlib.import_module("spark_pulse.tools.models")
scheduled = importlib.import_module("spark_pulse.tools.scheduled_deploys")


def _node(id_, *, control=False):
    return SimpleNamespace(
        id=id_, name=id_, address=id_, is_control_plane=control, state="alive"
    )


class Probes:
    def __init__(self, *, agent=True, room=True, free=None, reach="reachable"):
        self.agent, self.room, self.free, self.reach = agent, room, free or {}, reach

    def control_has_agent(self):
        return self.agent

    def control_has_room(self, needed):
        return self.room

    def node_free_bytes(self, record):
        return self.free.get(record.id)

    def node_reach(self, record):
        return self.reach


@pytest.fixture
def fleet(monkeypatch):
    nodes = [_node("a"), _node("b")]
    monkeypatch.setattr(dt, "_candidates", lambda: nodes)
    monkeypatch.setattr(dt, "_all_known", lambda: nodes + [_node("ctl", control=True)])
    return nodes


def test_a_pinned_node_that_holds_the_model_does_not_cage_the_lacking_one(fleet):
    # node:a is pinned; a tp2 run on a and b, a holds the model, b lacks it.
    targets = dt.resolve_run(
        mode="node:a",
        needed_bytes=10,
        run_nodes=["b"],
        probes=Probes(free={"a": 100, "b": 100}),
    )
    assert [(t.kind, t.node_id) for t in targets] == [(dt.KIND_NODE, "b")]
    assert "not among the nodes lacking" in dt.pin_override_note("a", ["b"])


def test_a_peer_pin_cannot_take_the_download_of_a_solo_run_on_the_control_node(fleet):
    # `download_on: node:a`, a solo run: it lands on the control node, which is
    # what `intent.landing_nodes` hands the planner, so that is where the
    # model is fetched (#392).
    targets = dt.resolve_run(
        mode="node:a",
        needed_bytes=10,
        run_nodes=["ctl"],
        probes=Probes(free={"a": 100}),
    )
    assert [t.kind for t in targets] == [dt.KIND_CONTROL]
    assert "not among the nodes" in dt.pin_override_note("a", ["ctl"])


def test_a_pinned_node_that_is_the_only_lacking_one_is_kept(fleet):
    targets = dt.resolve_run(
        mode="node:a",
        needed_bytes=10,
        run_nodes=["a"],
        probes=Probes(free={"a": 100}),
    )
    assert [(t.kind, t.node_id) for t in targets] == [(dt.KIND_NODE, "a")]


def test_a_named_node_is_a_default_not_a_cage_either(fleet):
    targets = dt.resolve_run(
        mode="control",
        requested_node="a",
        needed_bytes=10,
        run_nodes=["b"],
        probes=Probes(free={"b": 100}),
    )
    assert [t.node_id for t in targets] == ["b"]


def test_the_plan_says_when_a_pin_is_set_aside(fleet, monkeypatch):
    from spark_pulse.config import config
    from spark_pulse.tools import intent

    monkeypatch.setattr(type(config), "models_download_on", "node:a")
    warnings: list[str] = []
    intent._note_pin(warnings, ["b"])
    assert warnings and "b download for themselves" in warnings[0]


def test_rank_zero_must_be_reachable_not_merely_not_unreachable(fleet):
    with pytest.raises(ValueError) as caught:
        dt.resolve(
            mode="auto",
            needed_bytes=10,
            deploy_node="a",
            probes=Probes(agent=False, free={"a": 100}, reach="unknown"),
        )
    assert "unknown to the Hub" in str(caught.value) or "unknown" in str(caught.value)


def _running(job_id, node="a"):
    models._jobs[job_id] = {
        "id": job_id,
        "model": "m",
        "source": "hf",
        "status": "running",
        "target": "node",
        "node": node,
        "allow_patterns": None,
        "revision": None,
    }


@pytest.fixture
def one_source(monkeypatch):
    monkeypatch.setattr(
        models, "get_source", lambda s=None: {"name": "hf", "type": "hf_hub"}
    )


def test_a_retry_gets_the_running_job_before_any_target_is_decided(
    monkeypatch, one_source, fleet
):
    _running("r1")

    def boom(*a, **k):
        raise AssertionError("the target was resolved before the lookup")

    monkeypatch.setattr(dt, "resolve", boom)
    monkeypatch.setattr(models, "_plan_files", boom)
    try:
        assert models.start_download("m")["id"] == "r1"
        monkeypatch.setattr(dt, "nodes_lacking", lambda model, nodes: ["a"])
        jobs = models.start_downloads("m", run_nodes=["a", "b"])
        assert [j["id"] for j in jobs] == ["r1"]
        with pytest.raises(models.DownloadInProgress):
            models.start_download("m", revision="other")
    finally:
        models._jobs.pop("r1", None)


def test_a_second_run_on_other_nodes_reuses_matching_jobs_and_starts_the_rest(
    monkeypatch, one_source, fleet
):
    """A run lacking the model on a and b, with a job already on a (#392)."""
    _running("r3", node="a")
    monkeypatch.setattr(dt, "nodes_lacking", lambda model, nodes: ["a", "b"])
    monkeypatch.setattr(models, "_plan_files", lambda *a, **k: [])
    monkeypatch.setattr(
        dt,
        "resolve_run",
        lambda **k: [
            dt.Target(dt.KIND_NODE, "a", "a"),
            dt.Target(dt.KIND_NODE, "b", "b"),
        ],
    )
    started = []
    monkeypatch.setattr(
        models,
        "start_download",
        lambda model, **k: started.append(k["target"].node_id)
        or {"id": "new-" + k["target"].node_id},
    )
    try:
        jobs = models.start_downloads("m", run_nodes=["a", "b"])
    finally:
        models._jobs.pop("r3", None)
    assert [j["id"] for j in jobs] == ["r3", "new-b"]
    assert started == ["b"]


def test_a_job_on_the_same_node_for_other_files_is_refused_not_reused(
    monkeypatch, one_source, fleet
):
    """A job at revision A, then revision B on the same node (#392)."""
    models._jobs["r4"] = {
        "id": "r4",
        "model": "m",
        "source": "hf",
        "status": "running",
        "target": "node",
        "node": "a",
        "allow_patterns": None,
        "revision": "A",
    }
    monkeypatch.setattr(dt, "nodes_lacking", lambda model, nodes: ["a"])
    monkeypatch.setattr(models, "_plan_files", lambda *a, **k: [])
    monkeypatch.setattr(
        dt, "resolve_run", lambda **k: [dt.Target(dt.KIND_NODE, "a", "a")]
    )
    try:
        with pytest.raises(models.DownloadInProgress):
            models.start_downloads("m", revision="B", node="a", run_nodes=["a"])
    finally:
        models._jobs.pop("r4", None)


def test_a_run_whose_nodes_hold_the_model_gets_no_jobs_from_an_unrelated_download(
    monkeypatch, one_source, fleet
):
    _running("r5", node="b")
    monkeypatch.setattr(dt, "nodes_lacking", lambda model, nodes: [])
    try:
        assert models.start_downloads("m", run_nodes=["a"]) == []
    finally:
        models._jobs.pop("r5", None)


def test_a_different_explicit_node_is_a_409(fleet, one_source):
    _running("r2")
    try:
        assert models.start_download("m", node="a")["id"] == "r2"
        with pytest.raises(models.DownloadInProgress):
            models.start_download("m", node="b")
    finally:
        models._jobs.pop("r2", None)


def test_clearing_finished_jobs_between_two_completions_still_deploys(monkeypatch):
    deployed = []
    monkeypatch.setattr(scheduled, "_deploy", lambda e: deployed.append(e["id"]))
    entry = scheduled.schedule(
        model="m3",
        download_job_id="c1",
        download_job_ids=["c1", "c2"],
        request={"recipe_id": "r"},
    )
    scheduled.on_download_finished({"id": "c1", "model": "m3", "status": "completed"})
    # The job table forgets everything finished, as Clear finished does.
    tools.models.clear_finished_downloads()
    monkeypatch.setattr(tools.models, "get_download", lambda j: None)
    assert deployed == []
    scheduled.on_download_finished({"id": "c2", "model": "m3", "status": "completed"})
    assert deployed == [entry["id"]]
    assert scheduled.states_of(scheduled.get(entry["id"])) == {
        "c1": "completed",
        "c2": "completed",
    }


def test_another_jobs_completion_never_deploys_an_entry(monkeypatch):
    deployed = []
    monkeypatch.setattr(scheduled, "_deploy", lambda e: deployed.append(e["id"]))
    scheduled.schedule(model="m4", download_job_id="d1", request={"recipe_id": "r"})
    scheduled.on_download_finished(
        {"id": "other", "model": "m4", "status": "completed"}
    )
    assert deployed == []
