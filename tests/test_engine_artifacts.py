"""An engine's builds for nodes that run no container (#525)."""

from __future__ import annotations

import pytest

from spark_pulse.engines.registry import INDEX_KIND, parse_index

BUILD = {
    "url": "https://example.invalid/engine.tar.gz",
    "sha256": "a" * 64,
    "size": 7,
    "entry": "engine/server",
}


def _spec(artifacts):
    """The one spec of an index, as the registry reads it."""
    entry = {"spec": {"engine": "llama-cpp", "image": "i", "artifacts": artifacts}}
    (spec,) = parse_index({"kind": INDEX_KIND, "engines": [entry]}, "test")
    return spec


def test_a_mac_build_is_read_beside_the_image():
    spec = _spec({"darwin/arm64": BUILD})
    build = spec.artifacts["darwin/arm64"]
    assert (build.kind, build.size, build.entry) == ("archive", 7, "engine/server")
    # The image's platforms are not the builds': a Mac pulls no image.
    assert spec.arch == ["linux/arm64"]


@pytest.mark.parametrize(
    "wrong",
    [
        {"url": "http://example.invalid/engine.tar.gz"},
        {"url": "https://"},
        {"url": "https://me:secret@example.invalid/engine.tar.gz"},
        {"sha256": "abc"},
        {"sha256": "A" * 64},
        {"size": 0},
        {"entry": ""},
        {"entry": "/bin/sh"},
        {"entry": "../sh"},
        {"entry": "a//b"},
        {"kind": "venv"},
    ],
)
def test_a_build_the_agent_would_refuse_is_dropped_and_the_engine_kept(wrong):
    spec = _spec({"darwin/arm64": {**BUILD, **wrong}})
    assert spec.artifacts == {}
    assert spec.key == "llama-cpp/default"


@pytest.mark.parametrize(
    "artifacts",
    [None, [], "x", {"linux/arm64": BUILD}, {"darwin/": BUILD}, {"darwin/arm64": None}],
)
def test_what_is_not_a_mac_build_is_ignored(artifacts):
    assert _spec(artifacts).artifacts == {}


def test_a_dropped_build_is_logged_without_its_url(caplog):
    url = "https://me:secret@example.invalid/engine.tar.gz"
    _spec({"darwin/arm64": {**BUILD, "url": url}})
    assert "url" in caplog.text
    assert "secret" not in caplog.text
