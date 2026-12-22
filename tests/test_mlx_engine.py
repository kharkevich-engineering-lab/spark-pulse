"""An engine that is a program for a Mac and no image: MLX (#528)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from spark_pulse.engines.base import EngineSpec
from spark_pulse.engines.registry import engine_class
from spark_pulse.engines.solo import GenericEngine
from spark_pulse.tools import intent, recipe_fit
from spark_pulse.tools.runtime_errors import NativeRuntimeError

#: As `engines/mlx/engine.yaml` of spark-pulse-engine is to say it.
MLX = {
    "engine": "mlx",
    "image": "",
    "version": "0.1.0",
    "artifacts": {
        "darwin/arm64": {
            "url": "https://example.com/mlx-server-macos-arm64.tar.gz",
            "sha256": "a" * 64,
            "size": 156370997,
            "entry": "mlx-server/mlx-server",
        }
    },
    "runtime": {
        "serve": "mlx-server",
        "model_arg": "--model",
        "readiness": "/health",
        "models_endpoint": "/v1/models",
        "ports": {"api": 8080},
        "env": {"HF_HUB_OFFLINE": "1"},
        "param_flags": {"port": "--port", "host": "--host"},
    },
}
RECIPE = {
    "id": "r",
    "recipe_version": "2",
    "name": "R",
    "model": "mlx-community/Qwen3-0.6B-8bit",
    "engine": "mlx",
    "engines": {"mlx": {"args": "--max-tokens 4096"}},
}


@pytest.fixture
def mlx():
    spec = EngineSpec.model_validate(MLX)
    return engine_class(spec)(spec)


def test_it_is_rendered_from_its_spec(mlx):
    assert isinstance(mlx, GenericEngine)
    launch = mlx.render(RECIPE, params={"port": 8080, "gpu_memory_utilization": 0.8})
    assert launch.command.startswith(
        "mlx-server --model mlx-community/Qwen3-0.6B-8bit "
    )
    assert "--port 8080" in launch.command
    assert launch.command.endswith("--max-tokens 4096")
    assert "0.8" not in launch.command


def test_it_has_no_platform_for_an_image(mlx):
    # Not the default, which would offer it to every Spark.
    assert mlx.spec.arch == []
    assert EngineSpec(engine="x", image="ghcr.io/x/y").arch == ["linux/arm64"]


def test_a_run_of_it_elsewhere_says_it_needs_a_mac(mlx):
    with pytest.raises(NativeRuntimeError, match="only on a Mac"):
        intent._resolve_image(None, mlx, "mlx", "default", RECIPE, False, [])


def test_the_recipes_page_offers_it_where_there_is_a_mac(mlx):
    class Registry:
        def list(self):
            return [mlx.spec]

        def usable(self, _spec):
            return True

    with patch("spark_pulse.engines.get_registry", return_value=Registry()):
        variants = recipe_fit.variants()
    support = [{"engine": "mlx", "supported": True, "enabled": True}]
    recipe = {"id": "r", "engine_support": support}
    spark = recipe_fit.FleetNode("s", "spark", "linux/arm64")
    mac = recipe_fit.FleetNode("m", "mini", "darwin/arm64")
    assert recipe_fit.fit(recipe, [spark], variants).verdict == recipe_fit.WONT_RUN
    assert recipe_fit.fit(recipe, [spark, mac], variants).verdict == recipe_fit.RUNS
