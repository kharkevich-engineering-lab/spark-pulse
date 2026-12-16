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
    trees = models_tool._hub_manifest("acme/m", SOURCE, None, None)["trees"]
    for node, patterns in (("n1", ["*.gguf"]), ("n2", None)):
        models_tool._store_manifest("acme/m", COMMIT, "main", trees, node)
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


def _listing(files):
    return SimpleNamespace(
        present=bool(files),
        revision=COMMIT,
        files=[
            SimpleNamespace(
                path=name,
                size_bytes=size,
                sha256="",
                is_symlink=False,
                resolved=True,
            )
            for name, size in files
        ],
    )


def _presence_with(listing, monkeypatch):
    service = SimpleNamespace(list_snapshot=lambda *a, **k: listing)
    monkeypatch.setattr(models_tool, "_scope_of", lambda node: "n9")
    return models_tool.presence(
        "acme/standby", ["10.0.0.9"], services=lambda node: service
    )


def test_presence_never_asks_the_hub_for_a_node_with_nothing(hub, monkeypatch):
    models_tool._manifest_fetches.clear()

    def boom(*a, **k):
        raise AssertionError("a read path reached the hub")

    monkeypatch.setattr(models_tool, "_hub_manifest", boom)
    result = _presence_with(_listing([]), monkeypatch)
    assert result["nodes"][0]["present"] is False


def test_a_node_with_files_fetches_the_manifest_once_per_revision(hub, monkeypatch):
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    calls = []
    real = models_tool._hub_manifest

    def counted(*a, **k):
        calls.append(a)
        return real(*a, **k)

    monkeypatch.setattr(models_tool, "_hub_manifest", counted)
    listing = _listing([("config.json", 10)])
    _presence_with(listing, monkeypatch)
    _presence_with(listing, monkeypatch)
    assert len(calls) == 1
    assert models_tool._stored_copy("acme/standby", "n9", None) is not None


def test_a_standby_honours_the_filter_on_the_nodes_marker(hub, monkeypatch):
    """Empty manifest store, a filtered copy on the node: judged by its marker."""
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    listing = _listing([("m.gguf", 90)])
    whole = _presence_with(listing, monkeypatch)["nodes"][0]
    assert whole["state"] != "verified"  # config.json is missing from the whole

    models_tool._manifest_fetches.clear()
    listing.marker_json = json.dumps({"revision": COMMIT, "allow_patterns": ["*.gguf"]})
    narrowed = _presence_with(listing, monkeypatch)["nodes"][0]
    assert narrowed["state"] == "verified"


def test_a_full_copy_known_here_is_not_narrowed_by_the_nodes_marker(hub, monkeypatch):
    """A node replicated ``*.gguf`` earlier; this side holds the whole model."""
    models_tool._manifest_fetches.clear()
    # What a full download here left: the manifest in the store, no marker.
    trees = models_tool._hub_manifest("acme/standby", SOURCE, None, None)["trees"]
    models_tool._store_manifest("acme/standby", COMMIT, "main", trees, "n9")
    listing = _listing([("m.gguf", 90)])
    listing.marker_json = json.dumps({"revision": COMMIT, "allow_patterns": ["*.gguf"]})
    entry = _presence_with(listing, monkeypatch)["nodes"][0]
    assert entry["state"] == "partial"


@pytest.mark.parametrize(
    "raw", ["{not json", "", "[" * 100000, '"text"', '{"allow_patterns": 5}', "null"]
)
def test_a_bad_node_marker_says_nothing(raw):
    assert models_tool._node_marker_patterns(raw, COMMIT) is None


def test_one_nodes_bad_marker_does_not_fail_presence_for_the_others(hub, monkeypatch):
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    bad = _listing([("m.gguf", 90)])
    bad.marker_json = "[" * 100000
    monkeypatch.setattr(models_tool, "_scope_of", lambda node: "n9")
    listings = {"a": bad, "b": _listing([("config.json", 10), ("m.gguf", 90)])}
    result = models_tool.presence(
        "acme/standby",
        ["a", "b"],
        services=lambda node: SimpleNamespace(
            list_snapshot=lambda *a, **k: listings[node]
        ),
    )
    assert [n["node"] for n in result["nodes"]] == ["a", "b"]


def test_a_failed_fetch_leaves_the_copy_unverifiable_and_is_not_retried(
    hub, monkeypatch
):
    models_tool._manifest_fetches.clear()
    hub["info"] = RuntimeError("hub is down")
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    result = _presence_with(_listing([("config.json", 10)]), monkeypatch)
    assert result["nodes"][0]["present"] is False
    assert models_tool._fetch_manifest_once("acme/standby", "n9", None) is None


def test_a_presence_fetch_never_replaces_a_recorded_filter(hub, monkeypatch):
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    from spark_pulse.tools import hub_cache

    repo = str(models_tool.store_marker_repo("acme/standby", "n9", COMMIT))
    hub_cache.write_marker(repo, {"revision": COMMIT, "allow_patterns": ["*.gguf"]})
    _presence_with(_listing([("m.gguf", 90)]), monkeypatch)
    kept = hub_cache.read_marker(repo)
    assert kept["allow_patterns"] == ["*.gguf"] and "source" not in kept


def test_a_failed_marker_write_still_returns_the_stored_copy(hub, monkeypatch):
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )

    def boom(*a, **k):
        raise OSError("read-only")

    monkeypatch.setattr(models_tool.hub_cache, "write_marker", boom)
    found = models_tool._fetch_manifest_once("acme/standby", "n9", None)
    assert found is not None and found[0] == COMMIT


HELD = "a" * 40


def _held_here(monkeypatch, patterns):
    """This machine holds ``HELD`` with no manifest in its cache entry."""
    monkeypatch.setattr(
        models_tool.hub_cache,
        "verify_snapshot",
        lambda repo, revision=None, deep=False: {
            "state": "verified",
            "revision": HELD,
            "evidence": "structure",
            "allow_patterns": patterns,
        },
    )
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    models_tool._manifest_fetches.clear()


def test_a_node_is_judged_by_the_revision_held_here_not_the_hubs_head(hub, monkeypatch):
    """The hub has moved on; the nodes were sent what this machine holds."""
    _held_here(monkeypatch, None)
    hub["info"].sha = HELD
    asked = []
    real = models_tool._hub_manifest

    def counted(model, source, revision, patterns):
        asked.append(revision)
        return real(model, source, revision, patterns)

    monkeypatch.setattr(models_tool, "_hub_manifest", counted)
    listing = _listing([("config.json", 10), ("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert asked == [HELD]
    assert node["state"] == "verified"
    assert node["revision"] == HELD


def test_the_filter_known_here_is_kept_when_the_manifest_is_fetched(hub, monkeypatch):
    """A filtered copy here, the same files there, no marker on the node."""
    _held_here(monkeypatch, ["*.gguf"])
    hub["info"].sha = HELD
    listing = _listing([("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert node["state"] == "verified"


def test_a_stored_manifest_of_another_revision_is_not_the_one_judged_by(
    hub, monkeypatch
):
    """The store holds the hub's newer head for this node from an earlier ask."""
    models_tool._manifest_fetches.clear()
    monkeypatch.setattr(
        models_tool, "get_source", lambda name=None: dict(SOURCE, type="hf_hub")
    )
    # An earlier presence, before this machine held anything, stored the hub's
    # head: a revision with a file the held one does not have.
    hub["info"] = _info(
        [
            ("config.json", 10, "e" * 40, ""),
            ("m.gguf", 90, "f" * 40, SHA),
            ("added-later.bin", 5, "9" * 40, ""),
        ]
    )
    _presence_with(_listing([("config.json", 10)]), monkeypatch)
    assert models_tool._stored_copy("acme/standby", "n9", None)[0] == COMMIT

    _held_here(monkeypatch, None)
    hub["info"] = _info(
        [("config.json", 10, "e" * 40, ""), ("m.gguf", 90, "f" * 40, SHA)]
    )
    hub["info"].sha = HELD
    listing = _listing([("config.json", 10), ("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert node["revision"] == HELD
    assert node["state"] == "verified"


def test_a_revision_the_hub_no_longer_has_is_judged_by_another_copys_manifest(
    hub, monkeypatch
):
    """The repository's history was rewritten; the control node's store has it."""
    _held_here(monkeypatch, ["*.gguf"])
    # the manifest of HELD, stored for the copy on another machine
    hub["info"].sha = HELD
    fetched = models_tool._hub_manifest(
        "acme/standby", dict(SOURCE, type="hf_hub"), HELD, None
    )
    models_tool._store_manifest("acme/standby", HELD, "", fetched["trees"], "control")
    # and the hub now refuses the revision
    hub["info"] = RuntimeError("404 Revision Not Found")
    listing = _listing([("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert node["state"] == "verified"
    assert node["revision"] == HELD


def test_without_any_stored_manifest_a_vanished_revision_stays_unverifiable(
    hub, monkeypatch
):
    _held_here(monkeypatch, None)
    hub["info"] = RuntimeError("404 Revision Not Found")
    listing = _listing([("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert node["state"] != "verified"


def test_the_filter_is_read_from_the_marker_beside_a_copy_with_no_manifest(
    hub, monkeypatch
):
    """The report of a copy with no manifest names no filter; its marker does."""
    _held_here(monkeypatch, None)
    monkeypatch.setattr(
        models_tool.hub_cache,
        "read_marker",
        lambda repo: {"revision": HELD, "allow_patterns": ["*.gguf"]},
    )
    hub["info"].sha = HELD
    listing = _listing([("m.gguf", 90)])
    listing.revision = HELD
    node = _presence_with(listing, monkeypatch)["nodes"][0]
    assert node["state"] == "verified"
