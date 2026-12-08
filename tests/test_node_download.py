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
    repo = models_tool.manifest_store() / "models--acme--m"
    assert (repo / "refs" / "main").read_text() == COMMIT
    stored = json.loads((repo / "trees" / f"{COMMIT}.json").read_text())
    assert stored["files"]["m.gguf"]["lfs_sha256"] == SHA
