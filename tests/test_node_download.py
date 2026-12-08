"""A model download that runs on a node, through its agent (#287)."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

models_tool = importlib.import_module("spark_pulse.tools.models")

COMMIT = "c" * 40
SHA = "d" * 64


def _info(files):
    siblings = [
        SimpleNamespace(
            rfilename=name,
            size=size,
            blob_id=blob,
            lfs=SimpleNamespace(sha256=sha, size=size) if sha else None,
        )
        for name, size, blob, sha in files
    ]
    return SimpleNamespace(sha=COMMIT, siblings=siblings)


@pytest.fixture
def hub(monkeypatch):
    holder = {
        "info": _info(
            [("config.json", 10, "e" * 40, ""), ("m.gguf", 90, "f" * 40, SHA)]
        )
    }

    class Api:
        def __init__(self, **_):
            pass

        def model_info(self, model, revision=None, files_metadata=False):
            if isinstance(holder["info"], Exception):
                raise holder["info"]
            return holder["info"]

    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", Api)
    return holder


SOURCE = {
    "name": "hf",
    "endpoint": "https://huggingface.co",
    "token_secret": "hf_token",
}


def test_the_manifest_is_the_plan_narrowed_by_the_filter(hub):
    manifest = models_tool._hub_manifest("acme/m", SOURCE, None, ["*.gguf"])
    assert manifest["commit"] == COMMIT
    assert [p["path"] for p in manifest["plan"]] == ["m.gguf"]
    assert manifest["plan"][0]["sha256"] == SHA
    # the whole revision is kept for the verifier, not just the filtered part
    assert set(manifest["trees"]["files"]) == {"config.json", "m.gguf"}


def test_a_hub_failure_is_the_jobs_reason_and_never_carries_the_token(hub, monkeypatch):
    monkeypatch.setattr(models_tool, "_source_token", lambda s: "hf_secrettoken123")
    hub["info"] = RuntimeError("401 for hf_secrettoken123")
    with pytest.raises(models_tool.ManifestError) as caught:
        models_tool._hub_manifest("acme/m", SOURCE, None, None)
    assert "hf_secrettoken123" not in str(caught.value)
    assert "could not fetch the file list" in str(caught.value)


def test_a_file_with_no_hash_is_refused(hub):
    hub["info"] = _info([("a.bin", 5, "", "")])
    with pytest.raises(models_tool.ManifestError, match="no hash"):
        models_tool._hub_manifest("acme/m", SOURCE, None, None)


def test_a_filter_matching_nothing_is_refused(hub):
    with pytest.raises(models_tool.ManifestError, match="matches"):
        models_tool._hub_manifest("acme/m", SOURCE, None, ["*.nope"])


def test_the_node_path_is_home_relative_when_the_cache_is_under_home(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(models_tool.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("HF_HOME", str(tmp_path / ".cache" / "huggingface"))
    assert models_tool.node_repo_dir("a/b") == "~/.cache/huggingface/hub/models--a--b"
    monkeypatch.setenv("HF_HOME", "/data/hf")
    assert models_tool.node_repo_dir("a/b") == "/data/hf/hub/models--a--b"


def test_the_store_keeps_what_the_verifier_needs(hub):
    manifest = models_tool._hub_manifest("acme/m", SOURCE, None, None)
    models_tool._store_manifest("acme/m", COMMIT, "main", manifest["trees"])
    repo = models_tool.manifest_store() / "control" / "models--acme--m"
    assert (repo / "refs" / "main").read_text() == COMMIT
    stored = json.loads((repo / "trees" / f"{COMMIT}.json").read_text())
    assert stored["files"]["m.gguf"]["lfs_sha256"] == SHA


def _job(job_id, **over):
    job = {
        "id": job_id,
        "model": "acme/m",
        "source": "hf",
        "endpoint": "https://huggingface.co",
        "revision": None,
        "allow_patterns": None,
        "status": "queued",
        "target": "node",
        "node": "n1",
        "bytes_done": 0,
        "bytes_total": 0,
        "files_total": 0,
    }
    job.update(over)
    with models_tool._jobs_lock:
        models_tool._jobs[job_id] = job
    return job


def test_a_full_download_removes_the_marker_a_filtered_one_stored(hub, monkeypatch):
    from spark_pulse import tools

    sent = []

    class Service:
        def download_snapshot(self, *args, **kwargs):
            sent.append(kwargs["marker_json"])
            return SimpleNamespace(snapshot_path="/s", repo_path="/r", bytes_done=100)

    monkeypatch.setattr(
        models_tool, "_node_record", lambda node_id: SimpleNamespace(address="a")
    )
    monkeypatch.setattr(
        tools.node_service, "NodeServices", lambda: (lambda ref: Service())
    )
    import spark_pulse.tools.download_target as dt

    monkeypatch.setattr(dt, "node_ref", lambda record: record)
    monkeypatch.setattr(
        models_tool,
        "presence",
        lambda *a, **k: {"nodes": [{"state": "verified"}]},
    )
    target = SimpleNamespace(node_id="n1")
    stored = (
        models_tool.manifest_store()
        / "n1"
        / "models--acme--m"
        / "revisions"
        / COMMIT
        / ".spark-pulse"
        / "replica.json"
    )

    _job("filtered", allow_patterns=["*.gguf"])
    models_tool._run_node_download("filtered", SOURCE, target)
    assert sent[-1], "a filtered download sends its filter"
    assert stored.is_file()

    _job("full")
    models_tool._run_node_download("full", SOURCE, target)
    assert sent[-1] == "", "a full download sends none, so the node drops its own"
    assert not stored.exists()
    assert models_tool.get_download("full")["status"] == "completed"


def test_two_nodes_keep_their_own_filter_for_one_revision(hub, monkeypatch):
    for node, patterns in (("n1", ["*.gguf"]), ("n2", None)):
        models_tool._store_manifest("acme/m", COMMIT, "main", {}, node)
        if patterns:
            models_tool.hub_cache.write_marker(
                str(models_tool.store_marker_repo("acme/m", node, COMMIT)),
                models_tool.hub_cache.marker_payload(
                    "acme/m", COMMIT, {}, allow_patterns=patterns
                ),
            )
    one = models_tool._stored_copy("acme/m", "n1", None)
    two = models_tool._stored_copy("acme/m", "n2", None)
    assert one[2] == ["*.gguf"] and two[2] is None


def test_an_empty_store_refetches_the_manifest_before_giving_up(hub, monkeypatch):
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    found = models_tool._stored_copy("acme/standby", "n9", None)
    assert found is not None and found[0] == COMMIT
    hub["info"] = RuntimeError("hub is down")
    assert models_tool._stored_copy("acme/none", "n9", None) is None
