"""A run across several nodes downloads where it can be used (#287, #313)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.tools import download_target as dt

mock_models = importlib.import_module("spark_pulse.mock.models")
scheduled = importlib.import_module("spark_pulse.tools.scheduled_deploys")


def _node(id_, *, control=False):
    return SimpleNamespace(
        id=id_, name=id_, address=id_, is_control_plane=control, state="alive"
    )


class Probes:
    def __init__(self, *, agent=True, room=True, free=None, hub=None):
        self.agent, self.room, self.free = agent, room, free or {}

    def control_has_agent(self):
        return self.agent

    def control_has_room(self, needed):
        return self.room

    def node_free_bytes(self, record):
        return self.free.get(record.id)

    def node_reach(self, record):
        return "reachable"


@pytest.fixture
def fleet(monkeypatch):
    nodes = [_node("a"), _node("b")]
    monkeypatch.setattr(dt, "_candidates", lambda: nodes)
    monkeypatch.setattr(dt, "_all_known", lambda: nodes + [_node("ctl", control=True)])
    return nodes


def test_a_two_node_run_prefers_the_control_plane(fleet):
    targets = dt.resolve_run(
        mode="auto", needed_bytes=10, run_nodes=["a", "b"], probes=Probes()
    )
    assert [t.kind for t in targets] == [dt.KIND_CONTROL]


def test_a_two_node_run_with_no_control_agent_downloads_on_every_node(fleet):
    targets = dt.resolve_run(
        mode="auto",
        needed_bytes=10,
        run_nodes=["a", "b"],
        probes=Probes(agent=False, free={"a": 100, "b": 100}),
    )
    assert [(t.kind, t.node_id) for t in targets] == [
        (dt.KIND_NODE, "a"),
        (dt.KIND_NODE, "b"),
    ]
    assert "control node has no agent" in targets[0].reason


def test_a_node_without_room_refuses_at_schedule_time_naming_it(fleet):
    with pytest.raises(ValueError) as caught:
        dt.resolve_run(
            mode="auto",
            needed_bytes=50,
            run_nodes=["a", "b"],
            probes=Probes(agent=False, free={"a": 100, "b": 10}),
        )
    assert "b" in str(caught.value) and "a (" not in str(caught.value)


def test_one_node_runs_decide_as_before(fleet):
    targets = dt.resolve_run(
        mode="auto",
        needed_bytes=10,
        run_nodes=["a"],
        probes=Probes(agent=False, free={"a": 100}),
    )
    assert [(t.kind, t.node_id) for t in targets] == [(dt.KIND_NODE, "a")]


def test_a_pinned_setting_is_not_overridden_for_a_multi_node_run(fleet):
    targets = dt.resolve_run(
        mode="control", needed_bytes=10, run_nodes=["a", "b"], probes=Probes()
    )
    assert [t.kind for t in targets] == [dt.KIND_CONTROL]


def test_the_hub_reading_is_used_with_the_capability_and_the_mounts_without(
    monkeypatch,
):
    disks = [SimpleNamespace(mount="/", free_bytes=5)]
    stats = SimpleNamespace(
        disks=disks, hub=SimpleNamespace(path="/home/u/.cache", free_bytes=900)
    )
    service = SimpleNamespace(get_node_stats=lambda include=(): stats)
    monkeypatch.setattr(tools.node_service, "NodeServices", lambda: lambda ref: service)
    monkeypatch.setattr(dt, "node_ref", lambda record: record)
    record = _node("a")

    monkeypatch.setattr(dt, "has_capability", lambda node, name: True)
    assert dt.LiveProbes().node_free_bytes(record) == 900
    monkeypatch.setattr(dt, "has_capability", lambda node, name: False)
    assert dt.LiveProbes().node_free_bytes(record) == 5


def test_a_download_for_another_target_is_not_a_duplicate():
    job = {"model": "m", "status": "running", "target": "node", "node": "a"}
    models = importlib.import_module("spark_pulse.tools.models")
    models._jobs["x"] = dict(job, id="x")
    try:
        assert models._active_download_for("m", dt.Target("node", "a")) is not None
        assert models._active_download_for("m", dt.Target("node", "b")) is None
        assert models._active_download_for("m", dt.CONTROL) is None
    finally:
        models._jobs.pop("x", None)


def test_a_different_request_on_the_same_target_is_a_409_naming_the_job(monkeypatch):
    models = importlib.import_module("spark_pulse.tools.models")
    running = {
        "id": "j1",
        "model": "m",
        "source": "hf",
        "status": "running",
        "target": "node",
        "node": "a",
        "node_label": "a",
    }
    models._jobs["j1"] = running
    monkeypatch.setattr(models, "_plan_files", lambda *a, **k: [])
    monkeypatch.setattr(
        models, "get_source", lambda s=None: {"name": "hf", "type": "hf_hub"}
    )
    try:
        with pytest.raises(models.DownloadInProgress) as caught:
            models.start_download(
                "m", revision="other", target=dt.Target("node", "a", "a")
            )
        assert "j1" in str(caught.value)
    finally:
        models._jobs.pop("j1", None)


def test_a_schedule_waits_for_every_node_job(monkeypatch):
    deployed = []
    monkeypatch.setattr(
        scheduled, "_deploy", lambda entry: deployed.append(entry["id"])
    )
    entry = scheduled.schedule(
        model="m",
        download_job_id="j1",
        download_job_ids=["j1", "j2"],
        request={"recipe_id": "r"},
    )
    assert scheduled.jobs_of(entry) == ["j1", "j2"]
    monkeypatch.setattr(
        tools.models, "get_download", lambda j: {"id": j, "status": "running"}
    )
    scheduled.on_download_finished({"id": "j1", "model": "m", "status": "completed"})
    assert deployed == []
    monkeypatch.setattr(
        tools.models, "get_download", lambda j: {"id": j, "status": "completed"}
    )
    scheduled.on_download_finished({"id": "j2", "model": "m", "status": "completed"})
    assert deployed == [entry["id"]]


def test_one_failed_node_job_settles_the_schedule(monkeypatch):
    entry = scheduled.schedule(
        model="m2",
        download_job_id="k1",
        download_job_ids=["k1", "k2"],
        request={"recipe_id": "r"},
    )
    scheduled.on_download_finished(
        {"id": "k2", "model": "m2", "status": "failed", "error": "no space"}
    )
    settled = scheduled.get(entry["id"])
    assert settled["status"] == scheduled.STATUS_FAILED
    assert "no space" in settled["error"]


def test_a_node_without_tilde_paths_is_given_the_absolute_path(monkeypatch):
    models = importlib.import_module("spark_pulse.tools.models")
    record = _node("a")
    monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [record])
    monkeypatch.setattr(
        tools.node_facts,
        "facts_for",
        lambda node: SimpleNamespace(capabilities=[]),
    )
    monkeypatch.setattr(models, "hub_dir", lambda: models.Path.home() / ".cache/h/hub")
    assert models.node_repo_dir("org/m", "a").startswith("/")
    monkeypatch.setattr(
        tools.node_facts,
        "facts_for",
        lambda node: SimpleNamespace(capabilities=["tilde_paths"]),
    )
    assert models.node_repo_dir("org/m", "a").startswith("~/")


def _hub_setup(monkeypatch, facts):
    models = importlib.import_module("spark_pulse.tools.models")
    monkeypatch.setattr(models, "hub_dir", lambda: models.Path.home() / ".cache/h")
    monkeypatch.setattr(models, "_agent_lacks_tilde", lambda node: False)
    monkeypatch.setattr(models, "_facts_of", lambda node: facts)
    return models


def test_replication_goes_to_the_home_the_agent_reports(monkeypatch):
    models = _hub_setup(monkeypatch, SimpleNamespace(home="/home/peer"))
    assert models._node_hub("n") == "/home/peer/.cache/h"
    monkeypatch.setattr(models, "_agent_lacks_tilde", lambda node: True)
    assert models._node_hub("n") == str(models.hub_dir())


def test_an_agent_without_a_home_is_refused_with_an_update_and_logged_once(
    monkeypatch, caplog
):
    models = _hub_setup(monkeypatch, SimpleNamespace(home=""))
    models._HOME_REFUSAL_LOGGED.discard("n")
    with caplog.at_level("WARNING"):
        for _ in range(3):
            with pytest.raises(models._NodeHomeUnknown, match="update the agent on n"):
                models._node_hub("n")
    assert caplog.text.count("update the agent on n") == 1


def test_a_node_nothing_is_known_about_keeps_the_absolute_hub(monkeypatch):
    models = _hub_setup(monkeypatch, None)
    assert models._node_hub("n") == str(models.hub_dir())


def test_every_node_repo_dir_is_a_models_entry_directly_in_a_hub(monkeypatch):
    models = importlib.import_module("spark_pulse.tools.models")
    monkeypatch.setattr(models, "_agent_lacks_tilde", lambda node: False)
    for hf_home in ("/data/hf", str(models.Path.home() / "x")):
        monkeypatch.setenv("HF_HOME", hf_home)
        for node in (None, "n"):
            path = models.node_repo_dir("org/m", node)
            assert path.endswith("/hub/models--org--m"), path


def test_the_agents_hub_refusal_is_put_in_words(monkeypatch):
    models = importlib.import_module("spark_pulse.tools.models")
    said = models._repo_refusal(
        'repo_path "/x/models--a": must sit directly inside a hub directory'
    )
    assert "`models--*` folder directly inside a `hub` folder" in said
    assert models._repo_refusal("disk full") == "disk full"


def test_the_mock_twin_offers_start_downloads():
    assert callable(mock_models.start_downloads)
