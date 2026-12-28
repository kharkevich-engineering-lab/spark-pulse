"""Asking how big a model is must leave no trace in the hub cache.

An entry for the repository there (a ``models--org--name`` directory, refs,
locks, ``.no_exist``) reads as a model that is downloaded: the catalogue lists
it, planning calls it present and the "download it first" path never fires.
Run against a fake hub on a local port.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

REPO = "acme/big-model"
COMMIT = "a" * 40
INDEX = json.dumps(
    {
        "weight_map": {
            "a": "model-00001-of-00002.safetensors",
            "b": "model-00002-of-00002.safetensors",
        }
    }
).encode()
FILES = {
    "model.safetensors.index.json": INDEX,
    "config.json": b"{}",
}
SIZES = {
    "model-00001-of-00002.safetensors": 5_000_000_000,
    "model-00002-of-00002.safetensors": 4_000_000_000,
    "original/model.safetensors": 9_000_000_000,
}


class Hub(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def _send(self, body: bytes, head_only: bool, extra=None):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _serve(self, head_only: bool):
        path = self.path.split("?")[0]
        if path == f"/api/models/{REPO}" or path.startswith(
            f"/api/models/{REPO}/revision"
        ):
            siblings = [
                {"rfilename": n, "size": len(b), "blobId": "b" * 40}
                for n, b in FILES.items()
            ] + [
                {
                    "rfilename": n,
                    "size": z,
                    "blobId": "c" * 40,
                    "lfs": {"sha256": "d" * 64, "size": z, "pointerSize": 134},
                }
                for n, z in SIZES.items()
            ]
            body = json.dumps(
                {"id": REPO, "sha": COMMIT, "siblings": siblings}
            ).encode()
            return self._send(body, head_only, {"Content-Type": "application/json"})
        prefix = f"/{REPO}/resolve/"
        if path.startswith(prefix):
            name = path[len(prefix) :].split("/", 1)[1]
            if name in FILES:
                return self._send(
                    FILES[name],
                    head_only,
                    {"ETag": '"' + "e" * 40 + '"', "X-Repo-Commit": COMMIT},
                )
        self.send_response(404)
        self.send_header("X-Error-Code", "EntryNotFound")
        self.end_headers()

    def do_GET(self):
        self._serve(False)

    def do_HEAD(self):
        self._serve(True)


@pytest.fixture
def hub():
    server = HTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def real_models(monkeypatch, tmp_path):
    """The real models module with its hub cache in ``tmp_path``."""
    from spark_pulse import tools

    import importlib

    monkeypatch.setattr(tools, "models", tools.models)  # restored after the test
    real = importlib.import_module("spark_pulse.tools.models")  # the file, not the twin

    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hf" / "hub"))
    monkeypatch.setenv("HF_HUB_DISABLE_TELEMETRY", "1")
    import huggingface_hub.constants as c

    monkeypatch.setattr(c, "HF_HUB_CACHE", str(tmp_path / "hf" / "hub"))
    return real


def _everything_under(root):
    return (
        sorted(str(p.relative_to(root)) for p in root.rglob("*"))
        if root.exists()
        else []
    )


def test_the_listing_reads_the_index_and_leaves_the_cache_untouched(
    hub, real_models, tmp_path
):
    cache = tmp_path / "hf"
    before = real_models.list_models()

    listing = real_models.weight_listing(REPO, {"endpoint": hub})

    assert listing is not None
    assert listing["index"] == [
        "model-00001-of-00002.safetensors",
        "model-00002-of-00002.safetensors",
    ]
    assert _everything_under(cache) == []  # no refs, locks, .no_exist or blobs
    assert real_models.list_models() == before
    assert real_models.get_model(REPO) is None


def test_the_selection_from_that_listing_is_the_shards_not_the_copy(hub, real_models):
    from spark_pulse.tools import recipe_fit

    listing = real_models.weight_listing(REPO, {"endpoint": hub})
    files = [(f["path"], f["size"]) for f in listing["files"]]

    assert recipe_fit.select_weights(files, listing["index"], []) == 9_000_000_000


def test_an_index_that_will_not_answer_is_no_index_and_still_leaves_nothing(
    hub, real_models, tmp_path, monkeypatch
):
    FILES_BEFORE = dict(FILES)
    monkeypatch.setitem(FILES, "model.safetensors.index.json", b"not json")
    try:
        listing = real_models.weight_listing(REPO, {"endpoint": hub})
    finally:
        FILES.update(FILES_BEFORE)

    assert listing is not None and listing["index"] is None
    assert _everything_under(tmp_path / "hf") == []


def test_a_plan_and_a_refused_create_leave_the_model_absent(
    hub, real_models, tmp_path, monkeypatch
):
    """The path that matters: the plan asks the hub, and the model is still "not here"."""
    from spark_pulse.tools import recipe_fit

    recipe_fit._cache.clear()
    source = {"endpoint": hub}
    monkeypatch.setattr(real_models, "get_source", lambda _name=None: source)
    from spark_pulse import tools

    monkeypatch.setattr(tools, "models", real_models)

    weights = recipe_fit._loaded_weights(REPO, [], wait=10)  # what planning does
    assert weights == 9_000_000_000

    assert _everything_under(tmp_path / "hf") == []
    assert real_models.get_model(REPO) is None
    from spark_pulse.tools import intent

    present, _ = intent._present(REPO, real_models.get_model(REPO), [], [])
    assert present is False
