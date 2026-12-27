"""What an engine spec may ask of a node: caches under a home, no privilege
unless it says so, a warning for an unpinned image."""

import logging

import pytest
import yaml

from spark_pulse.engines import base
from spark_pulse.engines.base import EngineSpec, cache_mount_refusal
from spark_pulse.engines.registry import (
    SIMULATION_SPECS_DIR,
    _warned_unpinned,
    parse_index,
)


@pytest.mark.parametrize(
    "mount",
    [
        "/",
        "/etc",
        "~",
        "~/",
        "~/../etc",
        "~/.cache/../.ssh",
        "~/.ssh",
        "~/.ssh/keys",
        "~/.config/spark-pulse",
        "~/.docker",
        "~/.cache/spark-pulse/engine-home",
        "cache",
    ],
)
def test_cache_mounts_outside_a_cache_are_refused(mount):
    assert cache_mount_refusal(mount)
    spec = EngineSpec.model_validate(
        {"engine": "x", "runtime": {"cache_mounts": [mount, "~/.cache/huggingface"]}}
    )
    assert spec.runtime.cache_mounts == ["~/.cache/huggingface"]


@pytest.mark.parametrize(
    "mount",
    [
        "~/.cache/huggingface",
        "~/.cache/llama.cpp",
        "~/.cache/vllm/sub",
        "~/.triton",
        "~/.tilelang",
        "~/tiktoken_encodings",
    ],
)
def test_the_caches_the_published_specs_use_are_allowed(mount):
    assert cache_mount_refusal(mount) is None


def test_every_simulated_spec_keeps_all_its_cache_mounts():
    for path in SIMULATION_SPECS_DIR.glob("*.yaml"):
        data = yaml.safe_load(path.read_text())
        spec = EngineSpec.model_validate(data)
        assert spec.runtime.cache_mounts == data["runtime"]["cache_mounts"], path.name
        assert "privileged" in data["runtime"]["container"], path.name


def test_a_spec_that_does_not_say_is_not_privileged():
    spec = EngineSpec.model_validate({"engine": "x"})
    assert spec.runtime.container.privileged is False
    assert base.EngineContainer().privileged is False


def test_a_spec_without_a_digest_is_warned_about(caplog):
    _warned_unpinned.clear()
    index = {"engines": [{"engine": "x", "image": "reg/x", "version": "1"}]}
    with caplog.at_level(logging.WARNING, logger="spark_pulse.engines.registry"):
        parse_index(index, "idx")
        parse_index(index, "idx")
    warnings = [r for r in caplog.records if "by tag" in r.getMessage()]
    assert len(warnings) == 1
    assert "digest" in warnings[0].getMessage()


def test_a_spec_with_a_digest_is_not_warned_about(caplog):
    _warned_unpinned.clear()
    index = {"engines": [{"engine": "x", "image": "reg/x", "digest": "sha256:ab"}]}
    with caplog.at_level(logging.WARNING, logger="spark_pulse.engines.registry"):
        parse_index(index, "idx")
    assert not [r for r in caplog.records if "by tag" in r.getMessage()]
