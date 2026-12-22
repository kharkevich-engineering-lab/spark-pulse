"""An engine that is part of macOS, with its model in it (#562)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.engines import get_registry
from spark_pulse.engines.base import EngineArtifact, EngineError, EngineSpec
from spark_pulse.mock import profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import recipe_schema, recipe_sources
from spark_pulse.tools.backends.docker import lifecycle, planning
from spark_pulse.tools.runtime_errors import NativeRuntimeError

MAC = "10.9.0.7"
TERMS = "Apple's terms are not accepted: run `sudo fm license`"

#: As spark-pulse-engine is to say it.
SPEC = {
    "engine": "apple",
    "version": "0.1.0",
    "artifacts": {"darwin/arm64": {"kind": "system", "entry": "apple-model"}},
    "runtime": {
        "serve": "apple-model",
        "model_arg": "none",
        "readiness": "/health",
        "models_endpoint": "/v1/models",
        "ports": {"api": 8080},
        "param_flags": {"port": "--port", "host": "--host"},
    },
}
RECIPE = {
    "recipe_version": "2",
    "name": "Apple",
    "model": "none",
    "engine": "apple",
    "engines": {"apple": {}},
    "params": {"host": "0.0.0.0", "port": 8080},
}


def _payload():
    recipe = recipe_schema.parse_recipe(RECIPE)
    return recipe_sources.to_payload(recipe, "apple", "Apple")


@pytest.fixture
def mac(monkeypatch):
    registry = get_registry()
    spec = EngineSpec.model_validate(SPEC)
    monkeypatch.setattr(registry, "_fixed", [*registry._fixed, spec])

    profile = profiles.profile_for
    monkeypatch.setattr(
        profiles,
        "profile_for",
        lambda address: profiles.MAC_MINI_M6 if address == MAC else profile(address),
    )
    node = tools.node_registry.add_node(name="mini", address=MAC)
    facts = tools.node_facts.facts_for
    monkeypatch.setattr(
        tools.node_facts,
        "facts_for",
        lambda node_id: (
            SimpleNamespace(platform="darwin/arm64")
            if node_id == node.id
            else facts(node_id)
        ),
    )
    service = MockDockerService()
    service.address = MAC
    monkeypatch.setattr(
        tools.node_service.NodeServices,
        "for_address",
        lambda self, address, **_kw: service,
    )
    recipe = tools.recipes.get_recipe
    monkeypatch.setattr(
        tools.recipes, "get_recipe", lambda i: _payload() if i == "apple" else recipe(i)
    )
    monkeypatch.setattr(lifecycle, "probe_ready", lambda *_a, **_kw: True)
    return service


def _plan():
    return planning.plan("apple", nodes=[MAC], solo=False)


@pytest.mark.parametrize(
    "artifact",
    [
        {"kind": "archive", "entry": "a"},
        {"kind": "system", "entry": "something-else"},
        {"kind": "system", "entry": "apple-model", "size": 1},
    ],
)
def test_an_artifact_is_whole_or_refused(artifact):
    with pytest.raises(ValueError):
        EngineArtifact.model_validate(artifact)


def test_no_model_has_to_be_written_out():
    assert _payload()["model"] == ""
    forgotten = {k: v for k, v in RECIPE.items() if k != "model"}
    with pytest.raises(recipe_schema.RecipeValidationError):
        recipe_schema.parse_recipe(forgotten)


def test_it_is_planned_and_run_without_a_download(mac):
    plan = _plan()
    assert plan.model == "" and plan.model_present
    assert plan.image_ref == "macOS:apple-model"
    assert plan.image_present is True
    assert "HF_TOKEN" not in plan.container.env

    record = lifecycle.start(plan, wait=True)
    assert record["status"] == "running", record.get("error_message")
    (run,) = mac.native_runs.values()
    assert run["argv"][0] == "apple-model"
    assert run["argv"][run["argv"].index("--port") + 1] == str(plan.port)
    assert mac.artifacts == {}


def test_a_mac_that_cannot_serve_it_says_why(mac):
    mac.apple_model_refusal = TERMS
    plan = _plan()
    assert any(TERMS in warning for warning in plan.warnings)
    record = lifecycle.start(plan, wait=True)
    assert record["status"] == "error"
    assert TERMS in record["error_message"]
    assert mac.native_runs == {}


def _preflight(mac):
    report = tools.preflight.run(plan=_plan().to_dict(), services=lambda _node: mac)
    return report, {check["id"]: check for check in report["checks"]}


def test_the_pre_flight_has_nothing_to_download_or_size(mac):
    report, checks = _preflight(mac)
    assert report["blocking"] == []
    assert checks["image"]["status"] == "pass"
    assert checks["image"]["delay_bytes"] == 0
    assert checks["model"]["observed"] == "the model is part of macOS"
    assert "macOS keeps its model itself" in checks["memory"]["observed"]


def test_the_pre_flight_blocks_with_the_reason(mac):
    mac.apple_model_refusal = TERMS
    report, checks = _preflight(mac)
    assert report["verdict"] == "blocked"
    assert checks["image"]["status"] == "fail"
    assert TERMS in checks["image"]["observed"]


@pytest.mark.parametrize(
    ("engine", "model", "why"),
    [("apple", "org/other", "has its model in it"), ("vllm", "", "no model")],
)
def test_an_engine_and_its_recipe_agree_on_the_model(mac, engine, model, why):
    recipe = {"id": "r", "name": "R", "engine": engine, "model": model}
    with pytest.raises(EngineError, match=why):
        get_registry().engine(engine).render(recipe)


def test_a_home_nobody_named_is_left_as_written(mac):
    plan = _plan()
    plan.head.container.env["CACHE"] = "~/cache"
    assert lifecycle.start(plan, wait=True)["status"] == "running"
    (run,) = mac.native_runs.values()
    assert run["env"]["CACHE"] == "~/cache"


def test_another_node_is_told_it_needs_a_mac(mac):
    with pytest.raises(NativeRuntimeError, match="only on a Mac"):
        planning.plan("apple", nodes=[], solo=True)
