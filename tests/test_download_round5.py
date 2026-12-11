"""Job states are serialised and a node-side download satisfies its own deploy."""

from __future__ import annotations

import importlib
import threading
import time

from spark_pulse import tools
from spark_pulse.config import config

scheduled = importlib.import_module("spark_pulse.tools.scheduled_deploys")
mock_models = importlib.import_module("spark_pulse.mock.models")


def test_two_jobs_finishing_together_deploy_exactly_once(monkeypatch):
    deployed = []

    def deploy(entry):
        if scheduled._claim(entry["id"]):
            deployed.append(entry["id"])

    monkeypatch.setattr(scheduled, "_deploy", deploy)
    entry = scheduled.schedule(
        model="m5",
        download_job_id="t1",
        download_job_ids=["t1", "t2"],
        request={"recipe_id": "r"},
    )
    barrier = threading.Barrier(2)

    def finish(job_id):
        barrier.wait()
        scheduled.on_download_finished(
            {"id": job_id, "model": "m5", "status": "completed"}
        )

    threads = [threading.Thread(target=finish, args=(j,)) for j in ("t1", "t2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert deployed == [entry["id"]]
    assert scheduled.states_of(scheduled.get(entry["id"])) == {
        "t1": "completed",
        "t2": "completed",
    }


def test_a_solo_run_is_satisfied_by_a_download_on_the_control_node(monkeypatch):
    model = "nobody/solo-node-model"
    control = next(r for r in tools.node_registry.list_nodes() if r.is_control_plane)
    monkeypatch.setattr(type(config), "models_download_on", f"node:{control.id}")

    def plan():
        return tools.deploy_dispatch.plan_deployment(
            recipe_id="bundled/qwen2.5-0.5b-instruct",
            model=model,
            allow_missing_model=True,
        )

    assert plan()["model_present"] is False
    jobs = tools.models.start_downloads(model, run_nodes=[])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        states = [
            (tools.models.get_download(j["id"]) or {}).get("status") for j in jobs
        ]
        if all(st == "completed" for st in states):
            break
        time.sleep(0.1)
    try:
        assert plan()["model_present"] is True
    finally:
        mock_models._node_downloads.pop(model, None)
