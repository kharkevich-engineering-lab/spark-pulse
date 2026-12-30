"""Tests for the native solo deployment runtime.

The container side is driven through ``MockDockerService`` over
``MockDockerClient`` — the same fake the container-service contract test uses —
so the production ``DockerService`` code path is what actually runs. Recipes,
the model catalogue and the deployment record file are patched per test; the
engine registry is the bundled one (offline, no indexes).
"""

from __future__ import annotations

import importlib
import json
import os
import re
import threading
import time
from types import SimpleNamespace
from pathlib import Path
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.engines import EngineRegistry, Topology, reset_registry
from spark_pulse.mock.docker import MockDockerClient, MockDockerService
from spark_pulse.tools.docker import PullCancelled, PullStalled
from spark_pulse.tools.labels import (
    DEPLOYMENT_LABEL,
    GENERATION_LABEL,
    MANAGED_LABEL,
    RANK_LABEL,
    WORLD_SIZE_LABEL,
)
from spark_pulse.tools.ssh import SSHError, SSHErrorType

# pytest-env forces SIMULATION_MODE=1, so ``from spark_pulse.tools import
# native_runtime`` hands back the mock re-export. Patching module globals only
# reaches the implementation if we hold the real module, so resolve it here.
nr = importlib.import_module("spark_pulse.tools.native_runtime")
docker_images = importlib.import_module("spark_pulse.tools.backends.docker.images")
docker_lifecycle = importlib.import_module(
    "spark_pulse.tools.backends.docker.lifecycle"
)
docker_planning = importlib.import_module("spark_pulse.tools.backends.docker.planning")
docker_state = importlib.import_module("spark_pulse.tools.backends.docker.state")

# ── Fixtures ────────────────────────────────────────────────────────────────

V1_RECIPE = {
    "id": "qwen3-8b",
    "name": "Qwen3 8B",
    "model": "Qwen/Qwen3-8B",
    "container": "vllm-node",
    "command": (
        "vllm serve Qwen/Qwen3-8B --port {port} "
        "--tensor-parallel-size {tensor_parallel} "
        "--distributed-executor-backend ray"
    ),
    "defaults": {"port": 8000, "tensor_parallel": 1},
    "mods": [],
    "env": {},
}

V1_TP2 = {
    **V1_RECIPE,
    "id": "qwen3-8b-tp2",
    "defaults": {"port": 8000, "tensor_parallel": 2},
}

#: The three-node fleet's recipe. One GPU per node means the world size *is*
#: the node count, so a three-node deployment has to occupy three ranks.
V1_TP3 = {
    **V1_RECIPE,
    "id": "qwen3-8b-tp3",
    "defaults": {"port": 8000, "tensor_parallel": 3},
}

V1_SOLO_ONLY = {**V1_RECIPE, "id": "solo-only", "solo_only": True}
V1_CLUSTER_ONLY = {
    **V1_TP2,
    "id": "cluster-only",
    "cluster_only": True,
}
V1_MIN_NODES = {**V1_TP3, "id": "min-three", "min_nodes": 3}

V1_UNKNOWN_TAG = {
    **V1_RECIPE,
    "id": "gpt-oss-mxfp4",
    "name": "GPT-OSS MXFP4",
    "container": "vllm-node-mxfp4",
}

V1_NO_PORT = {
    **V1_RECIPE,
    "id": "qwen3-8b-noport",
    "command": "vllm serve Qwen/Qwen3-8B --port {port}",
    "defaults": {},
}

V1_WITH_MODS = {**V1_RECIPE, "id": "qwen3-8b-mods", "mods": ["fix-qwen"]}

V2_RECIPE = {
    "id": "generic",
    "name": "Generic",
    "model": "Qwen/Qwen3-8B",
    "recipe_version": "2",
    "container": "",
    "command": "",
    "params": {"host": "0.0.0.0"},
    "defaults": {"port": 30000},
    "mods": [],
    "env": {},
}

#: llama.cpp is the one engine the control plane resolves a *file* for, so
#: these describe a GGUF repository rather than a model id: the repository as
#: the node's hub holds it, the revision the catalogue records, and the two
#: shapes a snapshot comes in — one packing, or one per quantisation.
GGUF_MODEL = "PrismML/Bonsai-2-27B-GGUF"
GGUF_REV = "abc123def456"
GGUF_REPO = "/home/user/.cache/huggingface/hub/models--PrismML--Bonsai-2-27B-GGUF"
GGUF_FILE = (
    "/home/spark/.cache/huggingface/hub/models--PrismML--Bonsai-2-27B-GGUF"
    "/snapshots/abc123def456/bonsai-q4.gguf"
)
ONE_GGUF = [("README.md", 4096), ("bonsai-q4.gguf", 17_000_000_000)]
MANY_GGUF = [*ONE_GGUF, ("bonsai-q8.gguf", 29_000_000_000)]

LLAMA_RECIPE = {
    "id": "bonsai-gguf",
    "name": "Bonsai GGUF",
    "model": GGUF_MODEL,
    "recipe_version": "2",
    "engine": "llama-cpp",
    "container": "",
    "command": "",
    "defaults": {"port": 8080},
    "mods": [],
    "env": {},
}

#: The same recipe naming which packing it wants, which is the only place a
#: packing is ever named.
LLAMA_SELECTED = {
    **LLAMA_RECIPE,
    "id": "bonsai-gguf-q8",
    "args": "--hf-file bonsai-q8.gguf",
}

#: And one whose model is in no catalogue at all.
LLAMA_MISSING = {
    **LLAMA_RECIPE,
    "id": "bonsai-gguf-missing",
    "model": "PrismML/Never-Downloaded-GGUF",
}


#: An embeddings recipe, flattened the way the listing serves it.
V2_EMBEDDING = {
    **V2_RECIPE,
    "id": "qwen3-embedding",
    "name": "Qwen3 Embedding",
    "model": "Qwen/Qwen3-8B",
    "engine": "vllm",
    # Both engines are described, so the refusal below is about the kind and
    # not about the engine list.
    "engines": ["vllm", "sglang"],
    "serves": "embedding",
}

#: An image recipe on the one simulated engine whose *spec* claims the kind.
IMAGE_MODEL = "black-forest-labs/FLUX.2-klein-4B"
V2_IMAGE = {
    **V2_RECIPE,
    "id": "flux2-klein-image",
    "name": "FLUX.2 klein 4B",
    "model": IMAGE_MODEL,
    "engine": "vllm-omni",
    "engines": ["vllm-omni", "sglang"],
    "serves": "image",
    "params": {"host": "0.0.0.0"},
    "defaults": {"port": 8000},
    "args": "--served-model-name flux2-klein",
}

#: A video recipe on the same engine: the launch is the one pictures use.
V2_VIDEO = {
    **V2_IMAGE,
    "id": "clip-video",
    "name": "A video model",
    "serves": "video",
    "args": "--served-model-name clip",
}

RECIPES = {
    r["id"]: r
    for r in (
        V2_EMBEDDING,
        V2_IMAGE,
        V2_VIDEO,
        V1_RECIPE,
        V1_TP2,
        V1_TP3,
        V1_UNKNOWN_TAG,
        V1_NO_PORT,
        V1_WITH_MODS,
        V2_RECIPE,
        V1_SOLO_ONLY,
        V1_CLUSTER_ONLY,
        V1_MIN_NODES,
        LLAMA_RECIPE,
        LLAMA_SELECTED,
        LLAMA_MISSING,
    )
}

CATALOGUE = [
    {"id": "Qwen/Qwen3-8B", "source": "hf", "path": "/models/qwen3-8b"},
    {"id": IMAGE_MODEL, "source": "hf", "path": "/models/flux2-klein-4b"},
    {
        "id": GGUF_MODEL,
        "source": "hf",
        "path": f"{GGUF_REPO}/snapshots/{GGUF_REV}",
        "revision": GGUF_REV,
    },
]


@pytest.fixture
def registry(tmp_path):
    """Bundled engine specs only — no index fetching, no network."""
    reset_registry()
    with patch.object(type(config), "engine_indexes", property(lambda self: [])):
        instance = EngineRegistry(cache_dir=tmp_path / "engine-cache")
        with patch(
            "spark_pulse.tools.backends.docker.planning.get_registry",
            return_value=instance,
        ):
            yield instance
    reset_registry()


@pytest.fixture
def records(tmp_path):
    """Point the shared deployments.json at a temp file."""
    path = tmp_path / "deployments.json"
    with patch.object(tools.deployment_records, "RECORDS_FILE", path):
        yield path


@pytest.fixture
def recipes():
    with patch.object(
        tools.recipes, "get_recipe", side_effect=lambda rid, *a, **kw: RECIPES.get(rid)
    ) as mocked:
        yield mocked


@pytest.fixture
def catalogue():
    with patch.object(
        tools.models,
        "get_model",
        side_effect=lambda mid: next((m for m in CATALOGUE if m["id"] == mid), None),
    ) as mocked:
        yield mocked


@pytest.fixture
def docker():
    return MockDockerService(MockDockerClient())


@pytest.fixture
def native(registry, records, recipes, catalogue):
    """Everything a plan() call needs, wired to temp state."""
    return nr


# ── plan() ──────────────────────────────────────────────────────────────────


class TestPlan:
    def test_renders_the_same_script_the_engine_would(self, native, registry):
        """The plan's script is exactly what spark_pulse.engines renders."""
        plan = native.plan("qwen3-8b")

        engine = registry.engine("vllm", "default")
        expected = engine.render(
            V1_RECIPE,
            model=None,
            params={},
            extra_args=[],
            topology=Topology(nodes=[]),
            node_rank=0,
        )

        assert plan.ranks[0]["script"] == expected.script
        assert plan.launch_command == expected.command
        assert "--tensor-parallel-size 1" in plan.launch_command
        # The Ray backend never survives, and one node carries the rendezvous
        # flags exactly as two do.
        assert "--distributed-executor-backend" not in plan.launch_command
        assert plan.launch_command.endswith(
            "--nnodes 1 --node-rank 0 --master-addr 127.0.0.1 --master-port 29501"
        )
        assert plan.solo is True
        assert plan.node_count == 1


class TestServes:
    """A recipe's ``serves`` reaches the plan, the record and the command."""

    def test_an_embedding_recipe_plans_with_the_pooling_runner(self, native):
        plan = native.plan("qwen3-embedding")
        assert plan.serves == "embedding"
        assert plan.to_dict()["serves"] == "embedding"
        assert "--runner pooling" in plan.launch_command

    def test_the_record_keeps_what_the_run_serves(self, native):
        plan = native.plan("qwen3-embedding")
        assert native._record_from_plan(plan, "pending")["serves"] == "embedding"

    def test_a_recipe_without_the_field_plans_as_chat(self, native):
        plan = native.plan("qwen3-8b")
        assert plan.serves == "chat"
        assert native._record_from_plan(plan, "pending")["serves"] == "chat"
        assert "--runner" not in plan.launch_command

    def test_an_engine_that_cannot_serve_it_refuses_at_plan_time(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-embedding", engine="sglang")
        assert "serves embedding" in str(exc.value)

    def test_an_image_recipe_plans_on_an_engine_whose_spec_claims_it(self, native):
        plan = native.plan("flux2-klein-image")
        assert plan.serves == "image"
        assert native._record_from_plan(plan, "pending")["serves"] == "image"
        # The spec's fixed arguments sit after the model and the mapped params
        # and before the recipe's own; no LLM flag is rendered.
        assert plan.launch_command == (
            f"vllm serve {IMAGE_MODEL} --host 0.0.0.0 --port 8000 "
            "--omni --log-stats --served-model-name flux2-klein"
        )
        assert plan.gpu_memory_utilization is None

    def test_a_recipes_memory_figure_is_the_claim_and_not_the_intent(self, native):
        """`engines.<name>.memory_gib` gives a no-fraction run its claim before
        anything was measured. It is not what the run is: the same recipe with
        and without the figure is the same intent, so footprints measured
        before the figure was written still belong to it."""
        block = {"env": {}, "mods": []}
        silent = {**V2_IMAGE, "engine_specs": {"vllm-omni": block}}
        with patch.dict(RECIPES, {"flux2-klein-image": silent}):
            bare = native.plan("flux2-klein-image")
        assert bare.memory_budget[0]["claim_bytes"] is None

        claimed = {
            **V2_IMAGE,
            "engine_specs": {"vllm-omni": {**block, "memory_gib": 19.5}},
        }
        with patch.dict(RECIPES, {"flux2-klein-image": claimed}):
            plan = native.plan("flux2-klein-image")

        (entry,) = plan.memory_budget
        assert entry["claim_bytes"] == int(19.5 * 2**30)
        assert entry["claim_source"] == "recipe"
        assert plan.intent_hash == bare.intent_hash
        assert plan.launch_command == bare.launch_command

    def test_a_recipes_stages_are_the_claim_and_part_of_the_intent(
        self, native, monkeypatch
    ):
        """`engines.vllm-omni.stages` renders `--stage-overrides`, so it is
        what the run is and changes the intent; with no `memory_gib` the
        stages' fractions together are the claim, and a written figure wins."""
        from spark_pulse import tools

        gib = 2**30
        monkeypatch.setattr(
            tools.node_stats,
            "node_memory",
            lambda _service: tools.node_stats.NodeMemory(
                model="unified", total_bytes=100 * gib, free_bytes=90 * gib, held={}
            ),
        )
        block = {"env": {}, "mods": []}
        stages = [{"gpu_memory_utilization": 0.08}, {"gpu_memory_utilization": 0.08}]
        bare = {**V2_IMAGE, "engine_specs": {"vllm-omni": block}}
        staged = {
            **V2_IMAGE,
            "engine_specs": {"vllm-omni": {**block, "stages": stages}},
        }
        measured = {
            **V2_IMAGE,
            "engine_specs": {
                "vllm-omni": {**block, "stages": stages, "memory_gib": 16}
            },
        }
        with patch.dict(RECIPES, {"flux2-klein-image": bare}):
            plain = native.plan("flux2-klein-image")
        with patch.dict(RECIPES, {"flux2-klein-image": staged}):
            plan = native.plan("flux2-klein-image")
        with patch.dict(RECIPES, {"flux2-klein-image": measured}):
            figure = native.plan("flux2-klein-image")

        assert "--stage-overrides" in plan.launch_command
        assert plan.intent_hash != plain.intent_hash
        (entry,) = plan.memory_budget
        assert entry["claim_bytes"] == int(0.16 * 100 * gib)
        assert entry["claim_source"] == "fraction"
        (entry,) = figure.memory_budget
        assert entry["claim_bytes"] == 16 * gib
        assert entry["claim_source"] == "recipe"

    def test_a_request_with_no_params_is_refused_by_the_recipes_figure(
        self, native, monkeypatch
    ):
        """The console's picture and clip form sends `params: {}`. With nothing
        measured under that intent there was no claim and the answer was
        "ready"; the recipe's figure is read off the recipe, whatever the
        request names, so the same model on the same full node is refused."""
        from spark_pulse import tools
        from spark_pulse.tools import preflight

        gib = 2**30
        monkeypatch.setattr(
            tools.node_stats,
            "node_memory",
            lambda _service: tools.node_stats.NodeMemory(
                model="unified", total_bytes=128 * gib, free_bytes=60 * gib, held={}
            ),
        )
        block = {"env": {}, "mods": [], "memory_gib": 104}
        claimed = {**V2_IMAGE, "engine_specs": {"vllm-omni": block}}
        with patch.dict(RECIPES, {"flux2-klein-image": claimed}):
            empty = native.plan("flux2-klein-image", params={})
            pinned = native.plan("flux2-klein-image", params={"port": 8123})

        for plan in (empty, pinned):
            (entry,) = plan.memory_budget
            assert entry["claim_bytes"] == 104 * gib
            assert entry["claim_source"] == "recipe"
            assert entry["fits"] is False
        # The port is part of the intent, so what one request was seen holding
        # is not found by the other; the recipe's figure does not depend on it.
        assert empty.intent_hash != pinned.intent_hash

        report = preflight.run(
            plan={
                "model": "",
                "image_ref": "",
                "serves": "image",
                "memory_budget": empty.memory_budget,
            },
            targets=[
                preflight.NodeTarget(
                    id="control", label="spark-01", address="", is_control_plane=True
                )
            ],
            checker_factory=tools.preflight.checker_for,
            model_config=lambda _m: None,
        )
        assert report["verdict"] == "blocked"
        (check,) = [c for c in report["checks"] if c["id"] == preflight.CHECK_MEMORY]
        assert "the recipe says a run of this takes 104.0 GiB" in check["observed"]

    def test_a_memory_figure_is_ignored_for_an_engine_that_takes_a_fraction(
        self, native
    ):
        claimed = {**V2_RECIPE, "engine_specs": {"vllm": {"memory_gib": 5}}}
        with patch.dict(RECIPES, {V2_RECIPE["id"]: claimed}):
            plan = native.plan(V2_RECIPE["id"])
        (entry,) = plan.memory_budget
        assert entry["claim_source"] == "fraction"

    def test_a_video_recipe_plans_as_an_image_one_does(self, native):
        """Nothing is rendered for the kind: same serve line, same fixed
        arguments. What the plan and the record carry is what it serves."""
        plan = native.plan("clip-video")
        assert plan.serves == "video"
        assert native._record_from_plan(plan, "pending")["serves"] == "video"
        assert plan.launch_command == (
            f"vllm serve {IMAGE_MODEL} --host 0.0.0.0 --port 8000 "
            "--omni --log-stats --served-model-name clip"
        )

    def test_a_video_recipe_is_refused_by_an_engine_that_claims_only_chat(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("clip-video", engine="sglang")
        assert "recipe serves video, and sglang here serves only chat" in str(exc.value)

    def test_an_image_recipe_is_refused_by_an_engine_that_claims_only_chat(
        self, native
    ):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("flux2-klein-image", engine="sglang")
        assert "recipe serves image, and sglang here serves only chat" in str(exc.value)


class TestTopologyConstraints:
    """The constraints the recipe parser has always produced, now enforced."""

    def test_solo_only_refuses_more_than_one_node(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("solo-only", nodes=["a", "b"], solo=False)
        assert "solo_only" in str(exc.value)

    def test_solo_only_deploys_on_one_node(self, native):
        assert native.plan("solo-only").node_count == 1

    def test_cluster_only_refuses_one_node(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("cluster-only")
        assert "cluster_only" in str(exc.value)

    def test_cluster_only_accepts_two_nodes(self, native):
        assert native.plan("cluster-only", nodes=PAIR, solo=False).node_count == 2

    def test_min_nodes_is_enforced(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("min-three", nodes=["a", "b"], solo=False)
        assert "at least 3 nodes" in str(exc.value)

    def test_min_nodes_is_satisfied(self, native):
        plan = native.plan("min-three", nodes=NODES, solo=False)
        assert plan.node_count == 3


class TestCapacity:
    """One GPU per node, so tensor parallelism has to span nodes."""

    def test_two_way_parallelism_on_one_node_is_refused(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-8b-tp2")
        reason = str(exc.value)
        assert "one GPU per node" in reason
        assert "need 2, have 1" in reason

    def test_two_way_parallelism_across_two_nodes_is_planned(self, native):
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)
        assert plan.node_count == 2
        assert "--tensor-parallel-size 2" in plan.launch_command


class TestVersionGuard:
    """A legacy tag can map to an image too old for the rendered flags."""

    def _with_version(self, registry, version):
        spec = registry.get("vllm", "default")
        spec.framework_version = version
        return spec

    def test_an_old_vllm_is_refused_with_a_reason(self, native, registry):
        self._with_version(registry, "0.10.2")
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-8b")
        reason = str(exc.value)
        assert "0.10.2" in reason
        assert "0.11.1" in reason

    def test_the_first_supported_release_plans(self, native, registry):
        self._with_version(registry, "0.11.1")
        assert native.plan("qwen3-8b").launch_command

    def test_an_undeclared_version_warns_instead(self, native, registry):
        self._with_version(registry, "")
        plan = native.plan("qwen3-8b")
        assert any("0.11.1" in w for w in plan.warnings)

    def test_maps_a_v1_container_tag_to_the_engine_image(self, native):
        """``container: vllm-node`` resolves through the engine's legacy tags."""
        plan = native.plan("qwen3-8b")

        assert plan.engine == "vllm"
        assert plan.variant == "default"
        assert plan.image_ref.startswith(
            "ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/vllm"
        )
        assert plan.warnings == []

    def test_unknown_container_tag_warns_and_falls_back(self, native):
        """An unclaimed tag is a warning, not a failure."""
        plan = native.plan("gpt-oss-mxfp4")

        assert plan.image_ref
        assert any("vllm-node-mxfp4" in w for w in plan.warnings)

    def test_explicit_engine_override_wins_over_the_tag(self, native, registry):
        plan = native.plan("qwen3-8b", engine="vllm", variant="default")
        assert plan.engine == "vllm"
        assert plan.image_ref == registry.get("vllm", "default").image_ref

    def test_sglang_refuses_a_v1_recipe(self, native):
        """A vLLM command template cannot run on SGLang; plan says why."""
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-8b", engine="sglang")

        assert "sglang" in str(exc.value)
        assert "command" in str(exc.value)

    def test_sglang_accepts_a_v2_recipe(self, native):
        plan = native.plan("generic", engine="sglang")

        assert plan.engine == "sglang"
        assert "sglang.launch_server" in plan.launch_command
        assert plan.readiness_path == "/health"
        assert plan.rendezvous_port == 50000

    def test_missing_model_is_refused(self, native):
        """A model that is not in the catalogue stops the plan by default."""
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-8b", model="nobody/not-downloaded")

        assert "not in the local catalogue" in str(exc.value)

    def test_missing_model_allowed_explicitly(self, native):
        plan = native.plan(
            "qwen3-8b", model="nobody/not-downloaded", allow_missing_model=True
        )
        assert plan.model == "nobody/not-downloaded"

    def test_unknown_recipe_is_refused(self, native):
        with pytest.raises(native.NativeRuntimeError):
            native.plan("nope")

    def test_port_comes_from_the_recipe_when_it_has_one(self, native):
        assert native.plan("qwen3-8b").port == 8000

    def test_port_override_wins(self, native):
        plan = native.plan("qwen3-8b", params={"port": 9123})
        assert plan.port == 9123
        assert "--port 9123" in plan.launch_command

    def test_port_is_allocated_from_the_configured_range(self, native):
        """With no port anywhere, one is taken from default_port_range_*."""
        plan = native.plan("qwen3-8b-noport")

        assert config.default_port_range_start <= plan.port
        assert plan.port <= config.default_port_range_end
        assert f"--port {plan.port}" in plan.launch_command

    def test_allocation_skips_ports_already_deployed(self, native, records):
        first = native.plan("qwen3-8b-noport")
        records.write_text(
            json.dumps(
                [
                    {
                        "id": "other",
                        "status": "running",
                        "port": first.port,
                        "runtime": "native",
                    }
                ]
            )
        )
        second = native.plan("qwen3-8b-noport")
        assert second.port != first.port

    def test_mods_need_engine_support(self, native):
        recipe = {**V1_WITH_MODS, "command": "", "container": ""}
        with patch.object(
            tools.recipes, "get_recipe", side_effect=lambda rid, *a, **kw: recipe
        ):
            with pytest.raises(native.NativeRuntimeError) as exc:
                native.plan("qwen3-8b-mods", engine="sglang")
        assert "does not support" in str(exc.value)

    def test_container_spec_follows_the_engine_profile(self, native):
        spec = native.plan("qwen3-8b").container

        assert spec.name.startswith("spark-pulse-")
        assert spec.command == "sleep infinity"
        assert spec.privileged is True
        assert spec.ipc_host is True
        assert spec.network_host is True
        # Host networking publishes nothing: the engine binds the port itself.
        assert spec.port_mappings == []
        assert spec.ulimits == {"nofile": "1048576:1048576", "memlock": "-1"}
        assert spec.labels[MANAGED_LABEL] == "true"

    def test_the_engine_runs_as_the_operator_not_as_root(self, native):
        # The whole point: what the engine downloads into the bind-mounted hub
        # cache must be owned by the user whose cache it is. The uid itself is
        # resolved on the node, so the plan carries the sentinel.
        assert native.plan("qwen3-8b").container.user == nr.ENGINE_USER

    def test_hf_cache_is_mounted_at_the_container_home(self, native):
        mounts = native.plan("qwen3-8b").container.mounts
        assert nr.HF_CACHE_IN_CONTAINER in mounts.values()
        # Engine cache dirs land under the container home, which is *not*
        # /root: a non-root engine cannot even traverse root's home.
        assert all(not v.startswith("/root") for v in mounts.values())
        assert nr.CONTAINER_HOME in mounts.values()

    def test_nested_home_destinations_are_created_on_the_host_first(self, native):
        # /home/spark is a bind of engine-home; the caches are binds *beneath*
        # it. Docker mounts in path order and invents any missing nested
        # destination inside engine-home as root — which is how the operator's
        # engine came to find a root-owned ~/.cache on the real cluster. Each
        # of those paths is created, as the operator, before docker can.
        mounts = native.plan("qwen3-8b").container.mounts
        home_on_host = next(h for h, t in mounts.items() if t == nr.CONTAINER_HOME)
        wanted = nr._bind_sources_to_create(mounts)
        assert set(mounts) <= set(wanted)
        assert home_on_host + "/.cache/huggingface" in wanted
        assert wanted == sorted(wanted)

    def test_memlock_is_unlimited_even_when_the_engine_forgot_it(self):
        # The engine profile on the real cluster came from an OCI index that
        # predates memlock; running as the operator is our decision, so the
        # limit that needs is ours to add. An engine's own value wins.
        assert nr._engine_ulimits({"nofile": "1048576:1048576"}) == {
            "nofile": "1048576:1048576",
            "memlock": "-1",
        }
        assert nr._engine_ulimits({"memlock": "65536"})["memlock"] == "65536"
        assert nr._engine_ulimits(None) == {"memlock": "-1"}

    def test_without_a_home_bind_only_the_sources_are_created(self):
        mounts = {"/srv/a": "/data/a", "/srv/b": "/home/spark/.cache/x"}
        assert nr._bind_sources_to_create(mounts) == ["/srv/a", "/srv/b"]

    def test_hf_cache_is_mounted_exactly_once(self, native):
        # The engine declares ~/.cache/huggingface itself and HF_HOME targets
        # the same container path; docker refuses duplicate destinations.
        mounts = native.plan("qwen3-8b").container.mounts
        targets = list(mounts.values())
        assert targets.count(nr.HF_CACHE_IN_CONTAINER) == 1

    def test_every_mounted_cache_is_one_the_doctor_looks_at(self, native):
        # The doctor's engine-cache-ownership check reads `engine_cache_dirs()`
        # to decide which directories to ask a node about. A cache the deploy
        # binds but that list never named is a root-owned directory nothing
        # reports — which is the whole defect it was written for.
        import os

        known = {os.path.expanduser(d) for d in nr.engine_cache_dirs()}
        assert set(native.plan("qwen3-8b").container.mounts) <= known

    def test_env_carries_engine_and_recipe_variables(self, native):
        env = native.plan("qwen3-8b").container.env
        assert env["PYTORCH_CUDA_ALLOC_CONF"] == "expandable_segments:True"
        assert env["HF_HOME"] == "/home/spark/.cache/huggingface"
        # An engine that is not root has no business being told $HOME is.
        assert env["HOME"] == nr.CONTAINER_HOME

    def test_extra_args_are_appended_quoted(self, native):
        plan = native.plan("qwen3-8b", extra_args=["--enable-prefix-caching"])
        assert plan.launch_command.endswith("--enable-prefix-caching")

    def test_plan_is_json_serialisable(self, native):
        json.dumps(native.plan("qwen3-8b").to_dict())


# ── start() ─────────────────────────────────────────────────────────────────


class TestStart:
    def test_idle_container_then_mods_then_exec_then_ready(self, native, docker):
        plan = native.plan("qwen3-8b")

        record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"
        assert record["runtime"] == "native"
        assert record["container_name"] == plan.container.name
        assert record["engine"] == "vllm"
        assert record["image_ref"] == plan.image_ref
        assert record["pid"] is None
        assert record["port"] == plan.port

        container = docker.client.containers.get(plan.container.name)
        # The idle container is started first, then the script is exec'd into it.
        execs = container.executed_commands
        assert any(native.SCRIPT_PATH in cmd for cmd in execs)
        assert any("/proc/1/fd/1" in cmd for cmd in execs)

    def test_a_recipes_loras_are_made_ready_before_the_engine_and_kept_on_the_run(
        self, native, docker, monkeypatch
    ):
        """#691: the plan carries the list, every rank's container has each
        LoRA made ready after the mods and before the script, and the record
        keeps what a request can name."""
        lora = {
            "name": "retroanime",
            "repo": "krea/Krea-2-LoRA-retroanime",
            "file": "retroanime.safetensors",
            "trigger": "Purple retro anime style",
            "scale": 1.0,
            "path": "/loras/retroanime",
        }
        # Two more the plan leaves out: one for another engine, and one of
        # several files, which this engine cannot be given.
        elsewhere = {**lora, "name": "elsewhere", "engines": ["sglang-diffusion"]}
        pair = {**lora, "name": "pair", "files": {"transformer": lora["file"]}}
        del pair["file"]
        recipe = {
            **V1_RECIPE,
            "id": "with-loras",
            "loras": [lora, elsewhere, pair],
            "downloads": [{"repo": lora["repo"], "patterns": [lora["file"]]}],
        }
        monkeypatch.setitem(RECIPES, "with-loras", recipe)
        monkeypatch.setitem(
            globals(),
            "CATALOGUE",
            [*CATALOGUE, {"id": lora["repo"], "source": "hf", "path": "/models/lora"}],
        )

        plan = native.plan("with-loras")
        # How a client uses it is the plan's to say: it depends on the engine.
        use = {"request": {"lora": {k: lora[k] for k in ("name", "path", "scale")}}}
        lora = {**lora, "use": use}
        assert plan.loras == [lora]
        assert any("pair is several files" in w for w in plan.warnings)
        assert not any("elsewhere" in w for w in plan.warnings)
        record = native.start(plan, docker=docker, wait=True)
        assert record["loras"] == [lora]

        execs = docker.client.containers.get(plan.container.name).executed_commands
        made = next(i for i, cmd in enumerate(execs) if "lora-adapters.py" in cmd)
        started = next(i for i, cmd in enumerate(execs) if native.SCRIPT_PATH in cmd)
        assert made < started
        assert (
            "retroanime=krea/Krea-2-LoRA-retroanime:retroanime.safetensors"
            in execs[made]
        )

        # A run asked to serve another model keeps none: they were not made for it.
        assert native.plan("qwen3-8b").loras == []

    def test_the_record_is_persisted(self, native, docker, records):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)

        # Read back through the store rather than off the file: state lives
        # in the database now, and what this asserts is that the record
        # persisted, not where it landed.
        saved = tools.deployment_records.load()
        assert [d["id"] for d in saved] == [plan.deployment_id]
        assert saved[0]["runtime"] == "native"

    def test_container_carries_the_deployment_label(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)

        container = docker.client.containers.get(plan.container.name)
        assert container.labels[DEPLOYMENT_LABEL] == plan.deployment_id

    def test_container_dying_early_fails_with_logs(self, native, docker):
        """A container that exits before readiness fails, quoting its logs."""
        plan = native.plan("qwen3-8b")

        def _die(name):
            container = docker.client.containers.get(name)
            container.log_lines.append("CUDA error: out of memory")
            container.status = "exited"
            container.attrs["State"]["Running"] = False
            return {
                "status": "exited",
                "running": False,
                "id": container.id,
                "state": {},
            }

        with patch.object(docker, "get_container_status", side_effect=_die):
            record = native.start(plan, docker=docker, wait=True, ready_timeout=5)

        assert record["status"] == "error"
        assert "exited before the engine became ready" in record["error_message"]
        assert "CUDA error: out of memory" in record["error_message"]

    def test_readiness_timeout_fails(self, native, docker):
        plan = native.plan("qwen3-8b")
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            record = native.start(plan, docker=docker, wait=True, ready_timeout=1)

        assert record["status"] == "error"
        assert "did not become ready" in record["error_message"]

    def test_a_cluster_plan_is_no_longer_refused_by_the_runtime(self, native, docker):
        """The runtime starts every rank; the *dispatcher* still refuses one.

        Flipping the dispatcher is the step that removes the upstream cluster
        path, and it comes last. Until then the runtime is capable and the
        refusal lives in exactly one place — ``tools.deploy_dispatch``, which
        ``test_router_deployments`` covers.
        """
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)
        assert [r.rank for r in plan.rank_plans] == [0, 1]
        assert len(plan.ranks) == 2

    def test_start_without_waiting_returns_starting_not_running(self, native, docker):
        """It returns at once, and it says what is actually true.

        It used to write "running" here, before anything had answered — which
        is what made ``GET /api/deployments`` say *Running* over an engine
        that had exited 0.4s in, while ``GET /api/deployments/{id}``, which
        probes, said *starting*.
        """
        plan = native.plan("qwen3-8b")
        record = native.start(plan, docker=docker, wait=False)
        assert record["status"] == "starting"
        assert record.get("ready_at") is None

    def test_a_stop_during_readiness_is_not_overwritten_by_running(
        self, native, docker, monkeypatch
    ):
        """A stop that settles the record while start() awaits readiness keeps
        its verdict. start() releases the lifecycle lock for the wait, then
        re-checks under it before the terminal write — so 'running' is never
        written over a 'stopped' the stop set."""
        plan = native.plan("qwen3-8b")

        def settle_stopped(*_a, **_k):
            native._update_record(
                plan.deployment_id, status="stopped", stopped_at=native._now()
            )

        monkeypatch.setattr(docker_lifecycle, "_wait_ready", settle_stopped)
        record = native.start(plan, docker=docker, wait=True)
        assert record["status"] == "stopped"
        assert tools.deployment_records.load()[0]["status"] == "stopped"

    def test_a_readiness_failure_after_a_stop_is_not_written_as_error(
        self, native, docker, monkeypatch
    ):
        """A readiness timeout after a deliberate stop must not read as a crash:
        the error write is guarded by the same teardown re-check."""
        plan = native.plan("qwen3-8b")

        def settle_then_fail(*_a, **_k):
            native._update_record(
                plan.deployment_id, status="stopped", stopped_at=native._now()
            )
            raise native.NativeRuntimeError("readiness timed out")

        monkeypatch.setattr(docker_lifecycle, "_wait_ready", settle_then_fail)
        record = native.start(plan, docker=docker, wait=True)
        assert record["status"] == "stopped"
        assert tools.deployment_records.load()[0]["status"] == "stopped"


# ── The serve process, and what an errored record says ──────────────────────


#: What ``get_container_status`` answers for a container that is not there.
_MISSING = {"status": "missing", "running": False, "id": None, "state": {}}


class TestServeProcessLiveness:
    """The engine is an exec in a keepalive container, so the container lies.

    Seen on the two-node cluster: ``llama-server`` exited at t=0.4s on a flag
    llama.cpp had removed. The container stayed up — what it runs is ``sleep
    infinity`` — so the list said *Running* with nothing on the port, the
    detail said *starting*, and the only thing that eventually noticed was the
    readiness deadline, minutes later, with no reason attached.
    """

    @pytest.mark.parametrize(
        "command",
        [
            "cd /workspace && vllm serve m",
            "bash -lc 'vllm serve m'",
            "env FOO=1 sh run.sh",
            "python3 -m vllm.entrypoints.openai.api_server",
            "python3",
            "",
        ],
    )
    def test_a_command_with_no_nameable_program_gives_no_patterns(self, command):
        assert nr.serve_patterns(command) == []

    def test_a_python_script_is_named_by_its_basename(self):
        assert nr.serve_patterns("python3 /opt/app/serve.py --port 1") == [
            nr.SCRIPT_PATH,
            "serve.py",
        ]

    def test_the_patterns_are_the_script_and_the_program(self):
        """Plain substrings of a command line: the agent matches them."""
        assert nr.serve_patterns("llama-server --port 8000") == [
            nr.SCRIPT_PATH,
            "llama-server",
        ]

    def test_the_program_is_the_command_not_its_environment(self):
        """A recipe may prefix its command; an environment is not a process."""
        assert nr.serve_program("llama-server --port 8000") == "llama-server"
        assert nr.serve_program("NCCL_DEBUG=INFO vllm serve Qwen") == "vllm"
        assert nr.serve_program("env FOO=1 ggml-rpc-server -p 50052") == (
            "ggml-rpc-server"
        )
        assert nr.serve_program("") == ""

    def test_a_probe_that_cannot_answer_is_not_a_dead_process(self, docker):
        """Only *no such process* fails a run; an unread table is not that."""
        from spark_pulse.agent import agent_pb2 as pb

        with patch.object(
            docker,
            "probe_serve_process",
            return_value=pb.ServeProcessProbe(answered=False, detail="no table"),
        ):
            assert nr.serve_process_alive(docker, "c", "llama-server") is None

        with patch.object(
            docker, "probe_serve_process", side_effect=RuntimeError("node is gone")
        ):
            assert nr.serve_process_alive(docker, "c", "llama-server") is None

    def test_the_simulated_container_answers_the_probe(self, native, docker):
        """The mock exec is what makes the failure reproducible at all."""
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        name = plan.container.name
        command = plan.rank_plans[0].command

        container = docker.client.containers.get(name)
        assert nr.serve_process_alive(docker, name, command) is True

        container.serve_process_running = False
        assert nr.serve_process_alive(docker, name, command) is False

        # The agent reads the daemon's process table; nothing is exec'd in the
        # container, so nothing reaches the log the error is about to quote.
        assert not [line for line in container.executed_commands if "pgrep" in line]

    def test_a_dead_serve_process_fails_the_deploy_within_one_poll(
        self, native, docker
    ):
        """Not at the deadline: at the next poll, with the engine's own words."""
        plan = native.plan("qwen3-8b")

        def _engine_dies(name):
            try:
                container = docker.client.containers.get(name)
            except Exception:  # nothing created yet
                return dict(_MISSING)
            container.log_lines.append(
                'error while handling argument "--draft-max": '
                "the argument has been removed"
            )
            container.serve_process_running = False
            return {
                "status": "running",
                "running": True,
                "id": container.id,
                "state": {},
            }

        started = time.monotonic()
        with patch.object(docker, "get_container_status", side_effect=_engine_dies):
            with patch.object(docker_lifecycle, "probe_ready", return_value=False):
                record = native.start(plan, docker=docker, wait=True, ready_timeout=60)
        elapsed = time.monotonic() - started

        assert record["status"] == "error"
        assert "the serve process" in record["error_message"]
        assert "--draft-max" in record["error_message"]
        # The whole point: it did not sit out the sixty-second deadline.
        assert elapsed < 10, "the deploy waited for the readiness deadline"

    # ── After readiness (#354) ──────────────────────────────────────────

    def _running_run(self, native, docker):
        plan = native.plan("qwen3-8b")
        record = native.start(plan, docker=docker, wait=True)
        assert record["status"] == "running"
        return plan, docker.client.containers.get(plan.container.name)

    def test_a_healthy_run_is_alive(self, native, docker):
        plan, _ = self._running_run(native, docker)

        result = native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        assert result["verdict"] == "alive"

    def test_an_engine_that_exits_after_readiness_ends_in_error(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.log_lines.append("RuntimeError: NCCL watchdog abort on rank 1")
        container.serve_process_running = False

        result = native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        assert result["verdict"] == "dead"
        record = native.get_deployment(plan.deployment_id)
        assert record["status"] == "error"
        assert "rank 0" in record["error_message"]
        assert "NCCL watchdog abort" in record["error_message"]

    def test_a_silent_node_keeps_the_run_and_says_why(self, native, docker):
        plan, _ = self._running_run(native, docker)

        with patch.object(
            docker, "get_container_status", side_effect=RuntimeError("node is silent")
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "unknown"
        assert result["reason"].endswith("could not be asked")
        assert "node is silent" not in result["reason"]
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

    def test_a_table_that_cannot_be_read_is_not_a_death(self, native, docker):
        from spark_pulse.agent import agent_pb2 as pb

        plan, _ = self._running_run(native, docker)

        with patch.object(
            docker,
            "probe_serve_process",
            return_value=pb.ServeProcessProbe(answered=False, detail="no table"),
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "unknown"
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

    def test_refusals_with_the_process_up_leave_the_run_unverified(
        self, native, docker
    ):
        """Process-dead is the hard signal; a busy engine is not killed."""
        plan, _ = self._running_run(native, docker)

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            for _ in range(docker_lifecycle.LIVENESS_REFUSALS - 1):
                result = native.check_liveness(
                    plan.deployment_id, services=lambda _n: docker
                )
                assert result["verdict"] == "alive"
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "unknown"
        assert "keeps refusing" in result["reason"]
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

    def test_a_run_from_before_serve_patterns_is_never_ended_by_refusals(
        self, native, docker
    ):
        plan, container = self._running_run(native, docker)
        records = tools.deployment_records.load()
        for rank in records[0]["ranks"]:
            rank.pop("serve_patterns")
        tools.deployment_records.save(records)
        services = lambda _n: docker  # noqa: E731

        assert native.check_liveness(plan.deployment_id, services=services)[
            "verdict"
        ] == ("alive")

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            for _ in range(docker_lifecycle.LIVENESS_REFUSALS + 2):
                result = native.check_liveness(plan.deployment_id, services=services)

        assert result["verdict"] == "unknown"
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

        # A container that exited is still proof.
        container.stop()
        result = native.check_liveness(plan.deployment_id, services=services)
        assert result["verdict"] == "dead"
        assert native.get_deployment(plan.deployment_id)["status"] == "error"

    def test_a_restarting_rank_is_not_a_dead_one(self, native, docker):
        plan, container = self._running_run(native, docker)

        with patch.object(
            docker,
            "get_container_status",
            return_value={"status": "restarting", "running": False, "id": "x"},
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "unknown"
        assert "restarting" in result["reason"]
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

    def test_the_reason_is_the_same_text_on_every_pass(self, native, docker):
        plan, _ = self._running_run(native, docker)
        reasons = set()

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            for _ in range(docker_lifecycle.LIVENESS_REFUSALS + 3):
                result = native.check_liveness(
                    plan.deployment_id, services=lambda _n: docker
                )
                if result["verdict"] == "unknown":
                    reasons.add(result["reason"])

        assert len(reasons) == 1

    def test_what_a_refused_write_learned_is_kept_as_an_event(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.serve_process_running = False

        with patch.object(docker_lifecycle.state, "_record_error", return_value=None):
            with patch.object(docker_lifecycle.state, "publish_event") as published:
                result = native.check_liveness(
                    plan.deployment_id, services=lambda _n: docker
                )

        assert result["verdict"] == "skip"
        assert published.called
        assert "serve process is gone" in published.call_args.args[2]

    def test_a_plan_names_a_node_whose_agent_is_too_old(self, native):
        with patch.object(
            tools.agent_update, "lacks_liveness_probe", return_value=True
        ):
            plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert any(f"update the agent on {PAIR[0]}" in w for w in plan.warnings)

    def test_nothing_is_torn_down_when_the_write_is_refused(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.serve_process_running = False

        with patch.object(docker_lifecycle.state, "_record_error", return_value=None):
            native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        docker.client.containers.get(plan.container.name)  # still there

    def test_the_two_ways_a_container_is_gone_are_worded_apart(self, native, docker):
        plan, container = self._running_run(native, docker)

        with patch.object(
            docker,
            "get_container_status",
            return_value={"status": "missing", "running": False, "id": None},
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )
        assert "no longer exists" in result["reason"]

    def test_an_exited_container_says_it_exited(self, native, docker):
        plan, container = self._running_run(native, docker)

        with patch.object(
            docker,
            "get_container_status",
            return_value={"status": "exited", "running": False, "id": "x"},
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )
        assert "has exited" in result["reason"]

    def test_a_pass_that_adds_no_refusal_resets_the_count(self, native, docker):
        plan, _ = self._running_run(native, docker)
        services = lambda _n: docker  # noqa: E731

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            native.check_liveness(plan.deployment_id, services=services)
            assert docker_lifecycle._refusals[plan.deployment_id] == 1
            with patch.object(
                docker, "get_container_status", side_effect=RuntimeError("silent")
            ):
                result = native.check_liveness(plan.deployment_id, services=services)
            assert result["verdict"] == "unknown"
            assert plan.deployment_id not in docker_lifecycle._refusals

    def test_a_dead_engine_reaps_every_rank(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.serve_process_running = False

        native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        with pytest.raises(Exception):
            docker.client.containers.get(plan.container.name)

    def test_a_stop_that_lands_during_the_probe_wins(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.serve_process_running = False
        real = docker.probe_serve_process

        def _probe_while_a_stop_is_recorded(name, patterns):
            tools.deployment_records.update(
                plan.deployment_id, sync="in_progress", sync_intent="stop"
            )
            return real(name, patterns)

        with patch.object(
            docker, "probe_serve_process", side_effect=_probe_while_a_stop_is_recorded
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "skip"
        record = native.get_deployment(plan.deployment_id)
        assert record["status"] == "running"
        assert record["sync_intent"] == "stop"
        docker.client.containers.get(plan.container.name)  # the stop still has them

    def test_an_agent_without_the_op_says_it_needs_an_update(self, native, docker):
        plan, _ = self._running_run(native, docker)

        with patch.object(
            docker,
            "probe_serve_process",
            side_effect=RuntimeError("command carries no op"),
        ):
            result = native.check_liveness(
                plan.deployment_id, services=lambda _n: docker
            )

        assert result["verdict"] == "unknown"
        assert "update the agent" in result["reason"]

    def test_refusal_counts_of_runs_that_are_gone_are_dropped(self, native, docker):
        plan, _ = self._running_run(native, docker)
        docker_lifecycle._refusals["ghost"] = 3

        native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        assert "ghost" not in docker_lifecycle._refusals

    def test_an_answer_in_between_resets_the_refusals(self, native, docker):
        plan, _ = self._running_run(native, docker)
        services = lambda _n: docker  # noqa: E731

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            for _ in range(docker_lifecycle.LIVENESS_REFUSALS - 1):
                native.check_liveness(plan.deployment_id, services=services)
        native.check_liveness(plan.deployment_id, services=services)
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            result = native.check_liveness(plan.deployment_id, services=services)

        assert result["verdict"] == "alive"

    def test_a_run_that_is_not_running_is_not_judged(self, native, docker):
        plan, container = self._running_run(native, docker)
        container.serve_process_running = False
        native.stop_deployment(plan.deployment_id, docker=docker)

        result = native.check_liveness(plan.deployment_id, services=lambda _n: docker)

        assert result["verdict"] == "skip"

    @staticmethod
    def _engine_dies_in(docker):
        def _status(name):
            try:
                container = docker.client.containers.get(name)
            except Exception:  # nothing created yet, or already removed
                return dict(_MISSING)
            container.log_lines.append("vllm: command not found")
            container.serve_process_running = False
            return {"status": "running", "running": True, "id": container.id}

        return _status

    def test_a_gang_that_never_became_ready_is_torn_down(self, native, docker):
        """The cluster's failed runs left both ranks up on both machines: a
        keepalive outlives the engine it was there for."""
        plan = native.plan("qwen3-8b")

        with patch.object(
            docker, "get_container_status", side_effect=self._engine_dies_in(docker)
        ):
            with patch.object(docker_lifecycle, "probe_ready", return_value=False):
                record = native.start(plan, docker=docker, wait=True, ready_timeout=60)

        assert record["status"] == "error"
        with pytest.raises(Exception):
            docker.client.containers.get(plan.container.name)
        stored = native.get_deployment(plan.deployment_id)
        # The engine's last words were kept before the container went.
        assert "command not found" in stored["final_logs"]["0"]
        assert stored["orphans"] == []

    def test_the_background_watcher_tears_the_gang_down_too(self, native, docker):
        """`create_deployment` returns at launch; its watcher owns the verdict."""
        with (
            _one_service(docker),
            patch.object(
                docker,
                "get_container_status",
                side_effect=self._engine_dies_in(docker),
            ),
            patch.object(docker_lifecycle, "probe_ready", return_value=False),
        ):
            record = native.create_deployment("qwen3-8b")
            dep_id = record["id"]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                stored = native.get_deployment(dep_id) or {}
                if stored.get("status") == "error":
                    break
                time.sleep(0.05)

        assert stored["status"] == "error"
        assert "command not found" in stored["error_message"]
        assert "command not found" in stored["final_logs"]["0"]
        assert not [
            c for c in docker.client.containers.list(all=True) if dep_id in c.name
        ]

    def test_each_rank_container_is_noted_against_its_run_at_create(
        self, native, docker
    ):
        """So an event about a container that is later removed still links."""
        from spark_pulse.tools import node_events

        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=False)
        ids = [
            c.id
            for c in docker.client.containers.list(all=True)
            if plan.deployment_id in c.name
        ]
        assert ids
        assert node_events.runs_of(ids)[ids[0][:12]] == plan.deployment_id

    def test_list_and_detail_agree_when_the_container_is_up_but_never_ready(
        self, native, docker
    ):
        """The defect, in one assertion. The Runs row reads the list."""
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=False)

        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            listed = native.list_deployments(docker=docker)
            detail = native.status(plan.deployment_id, docker=docker)

        assert detail["ready"] is False
        assert detail["status"] == "starting"
        assert [d["status"] for d in listed] == ["starting"]

    def test_once_readiness_is_observed_both_say_running(self, native, docker):
        """And it keeps saying so when a probe blinks: it was ready once."""
        plan = native.plan("qwen3-8b")
        record = native.start(plan, docker=docker, wait=True)

        assert record["ready_at"]
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            listed = native.list_deployments(docker=docker)
            detail = native.status(plan.deployment_id, docker=docker)

        assert detail["status"] == "running"
        assert [d["status"] for d in listed] == ["running"]


class TestAnErroredRecordSaysWhy:
    """``status: error`` with ``error_message: null`` sends nobody anywhere.

    Seen twice on the cluster — a refused flag, a cache the engine could not
    write — and both times the reason was in ``docker logs`` and nowhere else.
    """

    def test_a_readiness_timeout_carries_the_log_tail(self, native, docker):
        plan = native.plan("qwen3-8b")
        complaint = "failed to open /root/.cache/llama.cpp: Permission denied"

        def _running_and_silent(name):
            try:
                container = docker.client.containers.get(name)
            except Exception:  # nothing created yet
                return dict(_MISSING)
            if complaint not in container.log_lines:
                container.log_lines.append(complaint)
            return {
                "status": "running",
                "running": True,
                "id": container.id,
                "state": {},
            }

        with patch.object(
            docker, "get_container_status", side_effect=_running_and_silent
        ):
            with patch.object(docker_lifecycle, "probe_ready", return_value=False):
                record = native.start(plan, docker=docker, wait=True, ready_timeout=1)

        assert record["status"] == "error"
        assert "did not become ready" in record["error_message"]
        assert complaint in record["error_message"]

    def test_a_dead_container_names_its_exit_code(self, native, docker):
        plan = native.plan("qwen3-8b")

        def _die(name):
            container = docker.client.containers.get(name)
            container.log_lines.append("CUDA error: out of memory")
            container.status = "exited"
            return {
                "status": "exited",
                "running": False,
                "id": container.id,
                "state": {"ExitCode": 137},
            }

        with patch.object(docker, "get_container_status", side_effect=_die):
            record = native.start(plan, docker=docker, wait=True, ready_timeout=5)

        assert record["status"] == "error"
        assert "exit code 137" in record["error_message"]
        assert "CUDA error: out of memory" in record["error_message"]

    def test_the_error_event_carries_the_records_own_text(self, native, docker):
        captured: list[tuple[str, str]] = []

        def _capture(event_type, deployment_id, message="", metadata=None):
            captured.append((event_type.value, message))

        plan = native.plan("qwen3-8b")
        with patch.object(docker_state, "publish_event", side_effect=_capture):
            with patch.object(docker_lifecycle, "probe_ready", return_value=False):
                record = native.start(plan, docker=docker, wait=True, ready_timeout=1)

        errors = [text for name, text in captured if name == "deployment_error"]
        assert errors == [record["error_message"]]

    def test_an_empty_reason_is_refused_rather_than_written(self, native, docker):
        """The blank field is the bug; a named one is at least reportable."""
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=False)

        record = nr._record_error(plan.deployment_id, "")

        assert record["status"] == "error"
        assert record["error_message"] == nr.UNEXPLAINED_ERROR

    def test_every_error_transition_goes_through_one_place(self):
        """The ratchet: a new failure path cannot forget to say why.

        Read off the source rather than exercised, because the property is
        *which function does the writing* — the same reason
        ``test_no_local_operations`` reads the source.
        """
        import ast

        package = Path(nr.__file__).parent / "backends" / "docker"
        writers = set()
        for node in (
            n
            for path in sorted(package.glob("*.py"))
            for n in ast.walk(ast.parse(path.read_text()))
        ):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                if any(
                    kw.arg == "status"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value == "error"
                    for kw in call.keywords
                ):
                    writers.add(node.name)

        assert writers == {"_record_error"}, (
            f"{sorted(writers)} write status=error directly; route them through "
            "_record_error so the record and the DEPLOYMENT_ERROR frame carry "
            "the same non-empty reason"
        )


# ── Image pull ──────────────────────────────────────────────────────────────


def _forget_image(docker, ref: str) -> None:
    """Drop an image from the simulated host so a deploy has to pull it.

    The mock client seeds the published engine images, which is what the
    Images page wants but not what a pull test wants.
    """
    try:
        docker.client.images.remove(ref)
    except Exception:
        pass


@contextmanager
def _no_pull_backoff():
    """Retry without the wait, so a retry test costs milliseconds.

    The backoff is real seconds in production on purpose — the point is to
    outlast a network hiccup — and a test that slept through three of them
    would add a minute to the suite to prove nothing about the waiting.
    """
    with patch.object(docker_images, "PULL_RETRY_BACKOFF_SECONDS", (0.0, 0.0)):
        yield


DIGEST_REF = "ghcr.io/example/vllm@sha256:" + "ab" * 32
REGISTRY_COPY = "127.0.0.1:5000/example/vllm@sha256:" + "ab" * 32


def _digest_pinned(plan):
    """The plan as the engine index hands it out: pinned by digest."""
    plan.image_ref = DIGEST_REF
    for rank_plan in plan.rank_plans:
        rank_plan.container.image = DIGEST_REF
    return plan


def _started_from(events) -> list[str]:
    return [
        meta["image_ref"]
        for name, meta in events
        if name == "deployment_container_started"
    ]


class TestRegistryCopy:
    """A node that image sync filled holds the image as
    `127.0.0.1:<port>/<repo>@<digest>`, and `docker run ghcr.io/…@<digest>`
    does not find it: a digest reference resolves per repository."""

    @pytest.fixture
    def events(self):
        class _Events(list):
            messages: list[tuple[str, str]]

        captured = _Events()
        captured.messages = []

        def _capture(event_type, deployment_id, message="", metadata=None):
            captured.append((event_type.value, metadata or {}))
            captured.messages.append((event_type.value, message))

        with patch.object(docker_state, "publish_event", side_effect=_capture):
            yield captured

    def test_a_node_holding_the_synced_copy_runs_from_it(self, native, docker, events):
        plan = _digest_pinned(native.plan("qwen3-8b"))
        _forget_image(docker, DIGEST_REF)
        docker.client.images.add(REGISTRY_COPY)

        record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"
        assert not [name for name, _ in events if name.startswith("image.pull")]
        assert _started_from(events) == [REGISTRY_COPY]

    def test_a_peer_pulls_through_its_relay_when_the_registry_holds_it(
        self, native, docker, events
    ):
        plan = _digest_pinned(native.plan("qwen3-8b"))
        _forget_image(docker, DIGEST_REF)
        with (
            patch.object(
                tools.registry, "node_reference", return_value="10.0.0.1:5000/x"
            ),
            patch.object(tools.registry, "relay_target", return_value="10.0.0.1:5000"),
            patch.object(docker_state, "_rank_is_here", return_value=False),
        ):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"
        assert docker.relayed_pulls == [(REGISTRY_COPY, "10.0.0.1:5000")]
        assert _started_from(events) == [REGISTRY_COPY]

    def test_the_control_node_pulls_the_copy_without_a_relay(
        self, native, docker, events
    ):
        plan = _digest_pinned(native.plan("qwen3-8b"))
        _forget_image(docker, DIGEST_REF)
        pulled: list[tuple[str, object]] = []
        real_pull = docker.pull_image

        def _pull(ref, *args, relay=None, **kwargs):
            pulled.append((ref, relay))
            return real_pull(ref, *args, relay=relay, **kwargs)

        with (
            patch.object(
                tools.registry, "node_reference", return_value="10.0.0.1:5000/x"
            ),
            patch.object(docker, "pull_image", side_effect=_pull),
        ):
            native.start(plan, docker=docker, wait=True)

        assert pulled == [(REGISTRY_COPY, None)]

    def test_a_failed_relayed_pull_falls_back_to_upstream(self, native, docker, events):
        """An agent too old to open a relay is a reason to take the long way,
        not to fail the deploy."""
        plan = _digest_pinned(native.plan("qwen3-8b"))
        _forget_image(docker, DIGEST_REF)
        real_pull = docker.pull_image

        def _pull(ref, *args, relay=None, **kwargs):
            if ref == REGISTRY_COPY:
                raise RuntimeError("connection refused")
            return real_pull(ref, *args, **kwargs)

        with (
            patch.object(
                tools.registry, "node_reference", return_value="10.0.0.1:5000/x"
            ),
            patch.object(tools.registry, "relay_target", return_value="10.0.0.1:5000"),
            patch.object(docker_state, "_rank_is_here", return_value=False),
            patch.object(docker, "pull_image", side_effect=_pull),
        ):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"
        assert _started_from(events) == [DIGEST_REF]
        said = [message for _, message in events.messages]
        assert any(
            "from the control node's registry" in m
            and f"pulling {DIGEST_REF} from its own registry instead" in m
            for m in said
        )

    def test_a_registry_without_the_image_is_never_a_source(
        self, native, docker, events
    ):
        plan = _digest_pinned(native.plan("qwen3-8b"))
        _forget_image(docker, DIGEST_REF)
        with patch.object(tools.registry, "node_reference", side_effect=lambda r: r):
            native.start(plan, docker=docker, wait=True)

        assert docker.relayed_pulls == []
        assert _started_from(events) == [DIGEST_REF]


class TestImagePull:
    """The pull is explicit and visible — the worst of the first hardware run."""

    def test_plan_reports_a_present_image(self, native, docker):
        """A pulled image is reported present, with its size, and no warning."""
        plan = native.plan("qwen3-8b")
        docker.client.images.add(plan.image_ref, size=26_843_545_600)

        with _one_service(docker):
            replanned = native.plan("qwen3-8b")

        assert replanned.image_present is True
        assert replanned.image_size_bytes == 26_843_545_600
        assert not any("will be pulled" in w for w in replanned.warnings)

    def test_plan_warns_when_the_image_is_absent(self, native, docker):
        """A missing image is a warning, never a planning failure."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.image_ref)
        with _one_service(docker):
            plan = native.plan("qwen3-8b")

        assert plan.image_present is False
        assert plan.image_size_bytes is None
        assert any("will be pulled" in w for w in plan.warnings)

    def test_start_pulls_the_image_and_emits_events(self, native, docker):
        """A missing image is pulled before the container, with progress."""
        events: list[tuple[str, dict]] = []

        def _capture(event_type, deployment_id, message="", metadata=None):
            events.append((event_type.value, metadata or {}))

        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        with patch.object(docker_state, "publish_event", side_effect=_capture):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"
        names = [name for name, _ in events]
        assert "image.pull.started" in names
        assert "image.pull.progress" in names
        assert "image.pull.completed" in names
        # The pull happens before the container exists.
        assert names.index("image.pull.completed") < names.index(
            "deployment_container_started"
        )
        percents = [
            meta["percent"] for name, meta in events if name == "image.pull.progress"
        ]
        assert percents and percents[-1] == 100.0
        assert docker.image_exists(plan.container.image)

    def test_start_skips_the_pull_when_the_image_is_present(self, native, docker):
        """No pull events when the host already has the image."""
        plan = native.plan("qwen3-8b")
        docker.client.images.add(plan.container.image)
        events: list[str] = []

        with patch.object(
            docker_state,
            "publish_event",
            side_effect=lambda t, *a, **kw: events.append(t.value),
        ):
            native.start(plan, docker=docker, wait=True)

        assert not [e for e in events if e.startswith("image.pull")]

    def test_a_failed_pull_fails_the_deployment(self, native, docker):
        """A pull failure surfaces as an errored deployment, not a stuck one."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        with _no_pull_backoff():
            with patch.object(
                docker, "pull_image", side_effect=RuntimeError("registry unreachable")
            ):
                record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "error"
        assert "registry unreachable" in record["error_message"]

    def test_a_stalled_pull_leaves_pulling_for_error(self, native, docker):
        """The defect: the stall fired on the node and the record never moved.

        The peer pulled 2.9 GB over a slow link, its watchdog gave up, docker
        discarded the partial download — and the deployment sat in "pulling"
        with no error, no stopped_at and no pull behind it, indefinitely.
        """
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        stall = PullStalled("no pull progress for 600s")

        def _stalls(ref, progress=None, **_kwargs):
            if progress is not None:
                progress(
                    {
                        "ref": ref,
                        "bytes_done": 2_900_000_000,
                        "bytes_total": 26_000_000_000,
                        "percent": 11.15,
                    }
                )
            raise stall

        events: list[str] = []
        with _no_pull_backoff():
            with patch.object(
                docker_state,
                "publish_event",
                side_effect=lambda t, *a, **kw: events.append(t.value),
            ):
                with patch.object(docker, "pull_image", side_effect=_stalls):
                    record = native.start(
                        plan, docker=docker, wait=True, initial_status="pulling"
                    )

        assert record["status"] == "error"
        assert record["stopped_at"]
        message = record["error_message"]
        assert "went silent" in message
        assert "no pull progress for 600s" in message
        assert "2.90 GB of 26.00 GB" in message
        assert "this machine" in message
        assert "deployment_error" in events
        # And the persisted record agrees — nothing is left in "pulling".
        assert nr.get_deployment(plan.deployment_id)["status"] == "error"

    def test_a_stalled_pull_names_the_node_it_stalled_on(self, native, docker):
        """Which machine could not reach the registry is half the answer."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)

        with _no_pull_backoff():
            with patch.object(
                docker,
                "pull_image",
                side_effect=PullStalled("no pull progress for 600s"),
            ):
                record = native.start(
                    plan,
                    docker=docker,
                    wait=True,
                    services=lambda _address: docker,
                )

        assert record["status"] == "error"
        assert "no bytes transferred" in record["error_message"]

    def test_a_pull_is_retried_before_the_deploy_is_failed(self, native, docker):
        """Docker keeps the layers it has, so attempt two resumes."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        real_pull = docker.pull_image
        attempts: list[int] = []

        def _flaky(ref, progress=None, **kwargs):
            attempts.append(1)
            if len(attempts) < nr.PULL_ATTEMPTS:
                raise PullStalled("no pull progress for 600s")
            return real_pull(ref, progress, **kwargs)

        with _no_pull_backoff():
            with patch.object(docker, "pull_image", side_effect=_flaky):
                record = native.start(plan, docker=docker, wait=True)

        assert len(attempts) == nr.PULL_ATTEMPTS
        assert record["status"] == "running"

    def test_the_retries_are_bounded(self, native, docker):
        """Three attempts, then the failure is real and is reported."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        attempts: list[int] = []

        def _always_stalls(ref, progress=None, **_kwargs):
            attempts.append(1)
            raise PullStalled("no pull progress for 600s")

        with _no_pull_backoff():
            with patch.object(docker, "pull_image", side_effect=_always_stalls):
                record = native.start(plan, docker=docker, wait=True)

        assert len(attempts) == nr.PULL_ATTEMPTS
        assert record["status"] == "error"
        assert f"{nr.PULL_ATTEMPTS} attempts" in record["error_message"]

    def test_a_teardown_during_a_retry_is_not_retried(self, native, docker):
        """A cancelled pull is a teardown, not a flaky link to try again."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        dep_id = plan.deployment_id
        attempts: list[int] = []

        def _fails_then_is_cancelled(ref, progress=None, **_kwargs):
            attempts.append(1)
            nr.cancel_pull(dep_id)
            raise RuntimeError("registry unreachable")

        with _no_pull_backoff():
            with patch.object(
                docker, "pull_image", side_effect=_fails_then_is_cancelled
            ):
                record = native.start(plan, docker=docker, wait=True)

        assert len(attempts) == 1
        assert record["status"] == "stopped"

    @pytest.mark.parametrize(
        "said",
        [
            # Podman, on the x86_64 lab node (#172).
            "Docker responded with status code 500: no image found in image "
            'index for architecture amd64, variant "", OS linux',
            # Docker's wording for the same thing.
            "no matching manifest for linux/amd64 in the manifest list entries",
        ],
    )
    def test_an_image_with_no_build_for_the_node_is_not_retried(
        self, native, docker, said
    ):
        """No attempt changes what platforms an image was built for."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        attempts: list[int] = []

        def _no_platform(ref, progress=None, **_kwargs):
            attempts.append(1)
            raise RuntimeError(said)

        with _no_pull_backoff():
            with patch.object(docker, "pull_image", side_effect=_no_platform):
                record = native.start(plan, docker=docker, wait=True)

        assert len(attempts) == 1
        assert record["status"] == "error"
        assert "1 attempt" in record["error_message"]

    def test_an_unreachable_node_does_not_strand_the_record_in_pulling(
        self, native, docker
    ):
        """Anything the pull phase raises settles the record, not just ours.

        The resolver itself can fail — a node that is not registered, an agent
        that stopped answering — and that used to escape ``start`` entirely,
        killing the background thread and leaving "pulling" behind forever.
        """
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)

        def _unreachable(_address):
            raise RuntimeError("no agent is connected")

        record = native.start(plan, docker=docker, wait=True, services=_unreachable)

        assert record["status"] == "error"
        assert "no agent is connected" in record["error_message"]
        assert nr.get_deployment(plan.deployment_id)["status"] == "error"
        assert record["stopped_at"]

    def test_the_record_shows_pulling_while_the_pull_runs(self, native, docker):
        """GET /api/deployments/{id} tells the truth during a long pull."""
        plan = native.plan("qwen3-8b")
        _forget_image(docker, plan.container.image)
        seen: list[str] = []

        real_pull = docker.pull_image

        def _watching_pull(ref, progress=None, **kwargs):
            record = nr.get_deployment(plan.deployment_id)
            seen.append(str((record or {}).get("status")))
            return real_pull(ref, progress, **kwargs)

        with patch.object(docker, "pull_image", side_effect=_watching_pull):
            native.start(plan, docker=docker, wait=True)

        assert seen == ["pulling"]


# ── Lifecycle ───────────────────────────────────────────────────────────────


class TestPerEngineBlocks:
    """A v2 recipe's non-default engine must not inherit the default's setup."""

    V2 = {
        "id": "two-engine",
        "recipe_version": "2",
        "name": "Two engines",
        "model": "Qwen/Qwen3-8B",
        "engine": "vllm",
        "params": {"port": 8000, "host": "0.0.0.0"},
        "engine_specs": {
            "vllm": {"env": {"VLLM_ONLY": "1"}, "mods": ["mods/vllm-only"]},
            "sglang": {"env": {"SGLANG_ONLY": "1"}, "mods": []},
        },
        "defaults": {"port": 8000},
        "env": {"VLLM_ONLY": "1"},
        "mods": ["mods/vllm-only"],
    }

    @pytest.fixture
    def two_engine(self, native):
        with patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: (
                self.V2 if rid == "two-engine" else RECIPES.get(rid)
            ),
        ):
            yield native

    def test_the_non_default_engine_gets_its_own_env(self, two_engine):
        plan = two_engine.plan("two-engine", engine="sglang")
        env = plan.container.env
        assert env.get("SGLANG_ONLY") == "1"
        assert "VLLM_ONLY" not in env

    def test_the_non_default_engine_gets_its_own_mods(
        self, two_engine, tmp_path, monkeypatch
    ):
        # The default engine's mods would otherwise be applied to an engine
        # that cannot even run them. A plan checks its mods exist, so this one does.
        from spark_pulse.tools import custom_files

        mod = tmp_path / "custom-mods" / "vllm-only"
        mod.mkdir(parents=True)
        (mod / "run.sh").write_text("#!/bin/bash\necho ok\n")
        monkeypatch.setattr(custom_files, "_CUSTOM_MODS_DIR", tmp_path / "custom-mods")
        assert two_engine.plan("two-engine", engine="sglang").mods == []
        assert two_engine.plan("two-engine", engine="vllm").mods == ["mods/vllm-only"]


class TestMods:
    """Mods are the part upstream's bash did for us; get the contract right."""

    @pytest.fixture
    def custom_mods(self, tmp_path, monkeypatch):
        """The operator's ``custom-mods`` directory, holding one real mod."""
        from spark_pulse.tools import custom_files

        monkeypatch.setattr(custom_files, "_CUSTOM_MODS_DIR", tmp_path / "custom-mods")
        mod = tmp_path / "custom-mods" / "fix-qwen"
        mod.mkdir(parents=True)
        (mod / "run.sh").write_text("#!/bin/bash\ncp t.jinja $WORKSPACE_DIR/x.jinja\n")
        (mod / "t.jinja").write_text("{}")
        return tmp_path

    def test_a_mod_named_the_way_upstreams_format_does_resolves(self, custom_mods):
        # Recipes name mods ``mods/<name>``, as upstream's recipe format does.
        assert nr._resolve_mod_dir("mods/fix-qwen").name == "fix-qwen"

    def test_a_bare_mod_name_resolves_too(self, custom_mods):
        assert nr._resolve_mod_dir("fix-qwen").name == "fix-qwen"

    def test_a_missing_mod_fails_the_deploy(self, custom_mods):
        # Skipping it silently costs 15 minutes and an unexplained engine error.
        with pytest.raises(nr.NativeRuntimeError, match="no run.sh"):
            nr._resolve_mod_dir("mods/not-here")

    def test_mods_run_with_workspace_dir_set_to_the_engine_workdir(
        self, native, docker, custom_mods
    ):
        plan = native.plan("qwen3-8b-mods")
        plan.mods = ["mods/fix-qwen"]

        native.start(plan, docker=docker, wait=True)

        container = docker.client.containers.get(plan.container.name)
        ran = [c for c in container.executed_commands if "run.sh" in c]
        assert ran, "the mod's run.sh was never executed"
        # Recipes reference mod-dropped files by bare name, so this must be the
        # image workdir, not /workspace.
        assert f"WORKSPACE_DIR={plan.workdir}" in ran[0]
        assert plan.workdir == "/workspace/vllm"


class TestRecordWrites:
    """``native_runtime`` still hands the store the whole list.

    That shape is not changing — it is what every caller here has — and it is
    no longer what gets written. The store diffs the set it is given, so a
    status change on one deployment costs one row rather than an UPDATE for
    every deployment on the machine.
    """

    def _seed(self, count):
        tools.deployment_records.save(
            [
                {"id": f"dep-{i}", "status": "running", "runtime": "native"}
                for i in range(count)
            ]
        )

    def test_updating_one_record_writes_only_that_row(self, records):
        store = importlib.import_module("spark_pulse.tools.deployment_records")
        self._seed(3)
        written: list[str] = []
        apply_record = store._apply

        def spy(row, record):
            changed = apply_record(row, record)
            if changed:
                written.append(row.id)
            return changed

        with patch.object(store, "_apply", spy):
            updated = nr._update_record("dep-1", status="stopped")

        assert updated["status"] == "stopped"
        assert written == ["dep-1"]

    def test_updating_one_record_leaves_the_others_as_they_were(self, records):
        self._seed(3)

        nr._update_record("dep-1", status="stopped")

        assert {r["id"]: r["status"] for r in tools.deployment_records.load()} == {
            "dep-0": "running",
            "dep-1": "stopped",
            "dep-2": "running",
        }

    def test_updating_a_record_that_is_gone_answers_none(self, records):
        self._seed(1)
        assert nr._update_record("dep-9", status="stopped") is None


class TestLifecycle:
    def _running(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        return plan

    def test_stop_removes_the_container_and_marks_the_record(self, native, docker):
        plan = self._running(native, docker)

        record = native.stop_deployment(plan.deployment_id, docker=docker)

        assert record["status"] == "stopped"
        assert record["stopped_at"]
        assert plan.container.name not in [
            c.name for c in docker.list_managed_containers()
        ]

    def test_delete_drops_the_record(self, native, docker, records):
        plan = self._running(native, docker)

        assert native.delete_deployment(plan.deployment_id, docker=docker) is True
        assert tools.deployment_records.load() == []

    def test_delete_of_an_unknown_deployment_is_false(self, native, docker):
        assert native.delete_deployment("nope", docker=docker) is False

    def test_logs_come_from_the_container(self, native, docker):
        plan = self._running(native, docker)
        logs = native.get_logs(plan.deployment_id, 100, docker=docker)
        assert plan.container.name in logs

    def test_a_stopped_deployment_still_has_its_logs(self, native, docker):
        """Teardown removes the container; the logs must not go with it.

        ``docker logs`` on a removed container is not "empty", it is "no such
        container" — so a deployment that died left an operator with a stopped
        card and a pane repeating ``Container '...' not found``, which is the
        one thing they already knew and says nothing about why it stopped.
        """
        plan = self._running(native, docker)
        live = native.get_logs(plan.deployment_id, 100, docker=docker)

        native.stop_deployment(plan.deployment_id, docker=docker)

        after = native.get_logs(plan.deployment_id, 100, docker=docker)
        assert "not found" not in after
        assert after == live

    def test_the_kept_logs_are_on_the_record(self, native, docker):
        """Persisted, so they survive the restart that loses every cache."""
        plan = self._running(native, docker)

        record = native.stop_deployment(plan.deployment_id, docker=docker)

        assert record["final_logs"]["0"]

    def test_a_live_container_still_wins(self, native, docker):
        """The kept copy is a fallback, not a replacement.

        A running deployment must read from the container, or the log pane
        freezes at whatever was captured the last time it stopped.
        """
        plan = self._running(native, docker)
        nr._update_record(plan.deployment_id, final_logs={"0": "stale"})

        assert native.get_logs(plan.deployment_id, 100, docker=docker) != "stale"

    def test_logs_for_an_unknown_deployment(self, native, docker):
        assert native.get_logs("nope", docker=docker) == "Deployment not found"

    def test_status_reports_readiness(self, native, docker):
        plan = self._running(native, docker)
        state = native.status(plan.deployment_id, docker=docker)

        assert state["ready"] is True
        assert state["status"] == "running"
        assert state["container"]["running"] is True

    def test_status_of_a_gone_container_is_stopped(self, native, docker):
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)

        state = native.status(plan.deployment_id, docker=docker)
        assert state["status"] == "stopped"

    def test_status_of_a_pulling_record_is_pulling(self, native, docker):
        """A record mid-creation has no container yet *by design*.

        The list endpoint was guarded; this one was not, so every deploy that
        had to pull reported itself stopped for the whole download — the very
        first symptom this project ever recorded.
        """
        plan = native.plan("qwen3-8b")
        native.persist_planned_record(plan, "pulling")

        state = native.status(plan.deployment_id, docker=docker)

        assert state["status"] == "pulling"
        assert state["container"]["status"] == "missing"

    def test_status_of_a_starting_record_with_no_container_is_starting(
        self, native, docker
    ):
        """The gang is about to be created under the lifecycle lock."""
        plan = native.plan("qwen3-8b")
        native.persist_planned_record(plan, "starting")

        state = native.status(plan.deployment_id, docker=docker)

        assert state["status"] == "starting"
        assert state["container"]["status"] == "missing"

    def test_logs_of_a_pulling_deployment_say_so(self, native, docker):
        """ "Container ... not found" answers a question nobody asked."""
        plan = native.plan("qwen3-8b")
        native.persist_planned_record(plan, "pulling")

        text = native.get_logs(plan.deployment_id, docker=docker)

        assert "still being pulled" in text
        assert plan.image_ref in text
        assert "not found" not in text

    def test_list_marks_records_whose_container_vanished(self, native, docker):
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)

        listed = native.list_deployments(docker=docker)
        assert [d["status"] for d in listed] == ["stopped"]

    def test_a_run_found_stopped_says_so_in_its_timeline(self, native, docker):
        """Reconciliation wrote "stopped" and told nobody, so the run's page
        showed Stopped over a timeline whose last word was "is serving on port
        8000". The stop is an event, once, naming the container and why."""
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)
        captured: list[tuple[str, str, str]] = []

        def _capture(event_type, deployment_id, message="", metadata=None):
            captured.append((event_type.value, deployment_id, message))

        with patch.object(docker_state, "publish_event", side_effect=_capture):
            native.list_deployments(docker=docker)
            native.list_deployments(docker=docker)

        stops = [c for c in captured if c[0] == "deployment_stopped"]
        assert len(stops) == 1
        assert stops[0][1] == plan.deployment_id
        assert plan.container.name in stops[0][2]

    def test_a_stop_in_progress_is_not_reported_twice(self, native, docker):
        """The stop holds the run's lock and writes its own event; finding its
        container gone halfway through is not a second stop."""
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)
        captured: list[str] = []

        def _capture(event_type, deployment_id, message="", metadata=None):
            captured.append(event_type.value)

        lock = docker_lifecycle._lifecycle_lock(plan.deployment_id)
        held = threading.Event()
        release = threading.Event()

        def _stopper():
            with lock:
                held.set()
                release.wait(5)

        worker = threading.Thread(target=_stopper)
        worker.start()
        try:
            held.wait(5)
            with patch.object(docker_state, "publish_event", side_effect=_capture):
                native.list_deployments(docker=docker)
        finally:
            release.set()
            worker.join(5)

        assert "deployment_stopped" not in captured

    def test_a_run_found_stopped_has_an_end_time(self, native, docker):
        """The key was there, holding None, so `setdefault` left it empty and
        the page showed a finished run with no "Ended" and no "Lasted"."""
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)

        native.list_deployments(docker=docker)

        assert native.get_deployment(plan.deployment_id)["stopped_at"]

    def test_listing_keeps_what_was_written_while_the_nodes_answered(
        self, native, docker
    ):
        """The list saved back the records it had loaded before asking the
        nodes: a run created meanwhile was dropped, and one deleted meanwhile
        came back."""
        dead = self._running(native, docker)
        docker.stop_container(dead.container.name)
        store = tools.deployment_records
        stored = store.get(dead.deployment_id)
        store.upsert({**stored, "id": "deleted-meanwhile"})
        ask = docker.list_managed_containers

        def _slow(*args, **kwargs):
            store.delete("deleted-meanwhile")
            store.upsert({**stored, "id": "created-meanwhile"})
            return ask(*args, **kwargs)

        with patch.object(docker, "list_managed_containers", side_effect=_slow):
            listed = native.list_deployments(docker=docker)

        assert {r["id"]: r["status"] for r in store.load()} == {
            dead.deployment_id: "stopped",
            "created-meanwhile": "running",
        }
        assert "deleted-meanwhile" not in [d["id"] for d in listed]

    def test_a_verdict_does_not_overwrite_a_restart_that_landed_first(
        self, native, docker
    ):
        """Judged on generation 1's missing container; generation 2 is up."""
        plan = self._running(native, docker)
        docker.stop_container(plan.container.name)
        store = tools.deployment_records
        ask = docker.list_managed_containers

        def _slow(*args, **kwargs):
            store.update(plan.deployment_id, generation=99)
            return ask(*args, **kwargs)

        with (
            patch.object(docker, "list_managed_containers", side_effect=_slow),
            patch.object(docker_state, "publish_event") as published,
        ):
            listed = native.list_deployments(docker=docker)

        assert [(d["status"], d["generation"]) for d in listed] == [("running", 99)]
        assert store.get(plan.deployment_id)["status"] == "running"
        published.assert_not_called()

    def test_a_run_recorded_while_the_nodes_answered_is_not_adopted_over(
        self, native, docker
    ):
        plan = self._running(native, docker)
        store = tools.deployment_records
        stored = store.get(plan.deployment_id)
        store.delete(plan.deployment_id)
        ask = docker.list_managed_containers

        def _slow(*args, **kwargs):
            store.upsert(stored)
            return ask(*args, **kwargs)

        with patch.object(docker, "list_managed_containers", side_effect=_slow):
            listed = native.list_deployments(docker=docker)

        assert store.get(plan.deployment_id) == stored
        assert [d["name"] for d in listed] == [stored["name"]]

    def test_list_leaves_a_pulling_record_alone(self, native, docker):
        """A record mid-creation has no container yet; the creator owns it
        under the lifecycle lock. Reconciling must not mark it stopped on the
        absence of a container that has not been created — that would race the
        creator into aborting its own deploy."""
        plan = native.plan("qwen3-8b")
        native.persist_planned_record(plan, "pulling")

        listed = native.list_deployments(docker=docker)
        assert [d["status"] for d in listed] == ["pulling"]

    def test_list_leaves_an_unlaunched_starting_record_alone(self, native, docker):
        """No `started_at`: the creator still owns it under the lifecycle lock."""
        plan = native.plan("qwen3-8b")
        native.persist_planned_record(plan, "starting")

        listed = native.list_deployments(docker=docker)
        assert [d["status"] for d in listed] == ["starting"]

    def test_list_judges_a_launched_starting_record_whose_container_is_gone(
        self, native, docker
    ):
        """A record now stays "starting" for the whole readiness window.

        Fifteen minutes, by default — and a control plane that restarts inside
        it takes the readiness watcher with it. Without this the record would
        say *starting* forever over a container that is not there. `started_at`
        is the evidence the gang was launched, written in the same locked block
        as "starting" and strictly after every rank exists.
        """
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=False)
        docker.stop_container(plan.container.name)

        listed = native.list_deployments(docker=docker)

        assert [d["status"] for d in listed] == ["stopped"]

    def test_list_adopts_an_unknown_labelled_container(self, native, docker, records):
        """Reconciliation: a managed container with no record is adopted."""
        plan = self._running(native, docker)
        tools.deployment_records.save([])  # the container outlives its record

        listed = native.list_deployments(docker=docker)

        assert [d["id"] for d in listed] == [plan.deployment_id]
        assert listed[0]["reconciled"] is True
        assert listed[0]["container_name"] == plan.container.name

    @pytest.mark.parametrize("mode", ["registry", "registry-seed"])
    def test_list_does_not_adopt_the_registry_or_its_copies(
        self, native, docker, records, mode
    ):
        """`spark-pulse-registry` shares the run-container prefix; a node-hosted
        registry is labelled managed, and must not turn into a run (#288)."""
        from spark_pulse.tools.docker import ContainerMetadata

        docker.run_container(
            "registry:3",
            "spark-pulse-registry",
            {},
            ContainerMetadata(mode=mode, privileged=False),
        )

        assert native.list_deployments(docker=docker) == []

    def test_a_registry_container_owns_no_gpu_process(self):
        from spark_pulse.tools import node_stats
        from spark_pulse.tools.docker import ContainerInfo, ContainerMetadata

        class Service:
            def list_managed_containers(self):
                return [
                    ContainerInfo(
                        id="abc123abc123abc",
                        name="spark-pulse-registry",
                        status="running",
                        image="registry:3",
                        labels=ContainerMetadata(mode="registry").to_labels(),
                    )
                ]

        assert node_stats._owners(Service()) == {}


# ── Port allocation ─────────────────────────────────────────────────────────


class TestDeleteTearsDown:
    def test_delete_stops_the_container_even_after_an_error(
        self, native, docker, records
    ):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        native._update_record(plan.deployment_id, status="error")

        native.delete_deployment(plan.deployment_id, docker=docker)

        # An errored deployment still owns a running container; dropping the
        # record without stopping it leaks the GPU.
        names = [c.name for c in docker.client.containers.list(all=True)]
        assert plan.container.name not in names


@contextmanager
def _one_service(docker):
    """Every node service in the deploy path is this one.

    `_docker_service` used to be the only seam because a solo rank went
    straight to `tools.docker`. It goes through the node resolver now — the
    same path a rank on a peer takes — so a test that wants one injected
    service pins the resolver too.
    """
    with (
        patch.object(docker_state, "_docker_service", return_value=docker),
        patch.object(
            docker_state, "rank_services", return_value=lambda _address: docker
        ),
    ):
        yield


class TestDeployDoesNotBlockOnAPull:
    """A 26 GB download must not hold one of the forty request threads.

    ``create_deployment`` is what ``POST /api/deployments`` calls on the
    request thread, so anything slow it does inline is a thread taken out of
    circulation for the duration.
    """

    @staticmethod
    def _wait_until(predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    @staticmethod
    def _endless_pull_stream(*_args, **_kwargs):
        """A pull that keeps producing chunks and never finishes."""

        def _stream():
            while True:
                time.sleep(0.01)
                yield {
                    "status": "Downloading",
                    "id": "layer-a",
                    "progressDetail": {"current": 1, "total": 1_000_000_000},
                }

        return _stream()

    @classmethod
    def _create_off_thread(cls, native, recipe_id: str) -> tuple[dict, float]:
        """Call create_deployment where a blocking one fails instead of hanging.

        The defect under test is precisely that the call does not return, so
        driving it from the test's own thread would wedge the suite rather
        than report anything.
        """
        out: dict = {}
        began = time.monotonic()

        def _call() -> None:
            out["record"] = native.create_deployment(recipe_id)

        caller = threading.Thread(target=_call, name="create-deployment", daemon=True)
        caller.start()
        caller.join(timeout=10)
        elapsed = time.monotonic() - began
        assert not caller.is_alive(), (
            "create_deployment never returned — it is still blocked on the "
            "image pull, holding a request thread"
        )
        return out["record"], elapsed

    def test_the_post_returns_while_the_image_is_still_pulling(
        self, native, docker, records
    ):
        """The call comes back in milliseconds, with the record in "pulling"."""
        image_ref = native.plan("qwen3-8b").container.image
        _forget_image(docker, image_ref)

        with _one_service(docker):
            with patch.object(
                docker.client.api, "pull", side_effect=self._endless_pull_stream
            ):
                record, elapsed = self._create_off_thread(native, "qwen3-8b")
                dep_id = record["id"]
                try:
                    assert elapsed < 1.0, (
                        f"create_deployment held the caller for {elapsed:.1f}s "
                        "while the image downloaded"
                    )
                    assert record["status"] == "pulling"
                    # And that is what a GET of the deployment reports too.
                    assert nr.get_deployment(dep_id)["status"] == "pulling"
                    assert self._wait_until(lambda: nr.pull_is_active(dep_id))
                finally:
                    nr.cancel_pull(dep_id)
                    self._wait_until(lambda: not nr.pull_is_active(dep_id))

    def test_a_present_image_still_starts_inline(self, native, docker, records):
        """Nothing is deferred when there is nothing slow to defer."""
        image_ref = native.plan("qwen3-8b").container.image
        docker.client.images.add(image_ref)

        with _one_service(docker):
            record = native.create_deployment("qwen3-8b")

        # "starting": the container is up and the watcher has the readiness
        # poll. The POST answers immediately either way.
        assert record["status"] == "starting"
        names = [c.name for c in docker.client.containers.list(all=True)]
        assert record["container_name"] in names

    def test_a_teardown_during_the_pull_stops_it(self, native, docker, records):
        """Deleting mid-pull ends the download instead of orphaning it."""
        image_ref = native.plan("qwen3-8b").container.image
        _forget_image(docker, image_ref)

        with _one_service(docker):
            with patch.object(
                docker.client.api, "pull", side_effect=self._endless_pull_stream
            ):
                record, _ = self._create_off_thread(native, "qwen3-8b")
                dep_id = record["id"]
                assert self._wait_until(lambda: nr.pull_is_active(dep_id))

                assert native.delete_deployment(dep_id, docker=docker) is True

                assert self._wait_until(
                    lambda: not nr.pull_is_active(dep_id)
                ), "the pull kept running for a deployment that no longer exists"

        assert nr.get_deployment(dep_id) is None
        # The pull never completed, so nothing was written to the image store.
        assert docker.image_exists(image_ref) is False

    def test_a_cancelled_pull_leaves_the_record_stopped_not_errored(
        self, native, docker, records
    ):
        """A deliberate teardown is not a crash, and must not read as one."""
        plan_obj = native.plan("qwen3-8b")
        _forget_image(docker, plan_obj.container.image)
        dep_id = plan_obj.deployment_id

        def _cancel_once_running(ref, progress=None, **kwargs):
            nr.cancel_pull(dep_id)
            raise PullCancelled(f"pull of {ref} cancelled")

        with patch.object(docker, "pull_image", side_effect=_cancel_once_running):
            record = native.start(plan_obj, docker=docker, wait=True)

        assert record["status"] == "stopped"
        assert record.get("error_message") is None

    def test_cancel_pull_reports_whether_there_was_one(self, native, docker):
        """Nothing in flight is not an error, just a False."""
        assert nr.cancel_pull("no-such-deployment") is False
        assert nr.pull_is_active("no-such-deployment") is False


class TestTeardownDoesNotStrandAContainer:
    """The lifecycle is serialised, so a teardown cannot race the launch.

    The bug: a stop or delete that lands after the pull but before the launch
    tore down the ranks it could see — none, because the launch had not run
    yet — marked the record gone, and then the background start launched a
    container for a record nobody would ever tear down again. One stranded
    rank, holding the GPU, invisible to the page.
    """

    @staticmethod
    def _wait_until(predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_a_delete_during_the_create_phase_launches_nothing(
        self, native, docker, records
    ):
        """A delete that completes mid-start aborts the launch, cleanly.

        The pull is the one part of a start that runs outside the lifecycle
        lock, so it is where a delete can slip in and finish first. Here the
        pull is held open, the delete runs to completion, and only then does
        the pull return — at which point the start must notice the record is
        gone and create no container at all.
        """
        image_ref = native.plan("qwen3-8b").container.image
        _forget_image(docker, image_ref)

        pull_started = threading.Event()
        release_pull = threading.Event()

        def _barrier_pull(ref, progress=None, cancel=None, **_kwargs):
            # Ignore the cancel hook on purpose: this test is about the window
            # *after* the pull, where the cancel flag no longer helps because
            # the pull has already unregistered it.
            pull_started.set()
            assert release_pull.wait(timeout=5), "the test never released the pull"
            docker.client.images.add(ref)
            return {"image_ref": ref, "percent": 100.0}

        with _one_service(docker):
            with patch.object(docker, "pull_image", side_effect=_barrier_pull):
                record = native.create_deployment("qwen3-8b")
                dep_id = record["id"]
                assert record["status"] == "pulling"
                assert pull_started.wait(timeout=5), "the pull never began"

                # The delete finishes before the pull returns: it tears down
                # nothing (no container exists yet) and drops the record.
                assert native.delete_deployment(dep_id, docker=docker) is True
                assert native.get_deployment(dep_id) is None

                # Now let the pull complete. The start resumes, sees the record
                # is gone, and must launch nothing.
                release_pull.set()
                assert self._wait_until(
                    lambda: not any(
                        t.name == f"native-deploy-{dep_id}"
                        for t in threading.enumerate()
                    )
                ), "the background deploy thread never finished"

        assert native.get_deployment(dep_id) is None
        names = [c.name for c in docker.client.containers.list(all=True)]
        assert not any(dep_id in name for name in names), (
            "a container was launched for a deployment that had already been "
            "deleted — the exact strand the lifecycle lock exists to prevent"
        )

    def test_a_deposed_leaders_deploy_thread_stops_without_writing_an_error(
        self, native, docker, records
    ):
        """NotLeader out of the background start ends the thread: it neither
        writes an error over a record it no longer owns nor carries on."""
        from spark_pulse.tools import leadership
        from spark_pulse.tools.backends.docker import state

        image_ref = native.plan("qwen3-8b").container.image
        _forget_image(docker, image_ref)

        def _deposed(*_a, **_k):
            raise leadership.NotLeader("the lease no longer names this process")

        with _one_service(docker):
            with patch.object(docker, "pull_image", side_effect=_deposed):
                with patch.object(state, "_record_error") as record_error:
                    record = native.create_deployment("qwen3-8b")
                    dep_id = record["id"]
                    assert self._wait_until(
                        lambda: not any(
                            t.name == f"native-deploy-{dep_id}"
                            for t in threading.enumerate()
                        )
                    ), "the deploy thread did not stop"
        record_error.assert_not_called()

    def test_a_record_a_dead_leader_left_pulling_is_settled_by_recovery(
        self, native, docker, records
    ):
        """No thread anywhere works on it: the new leader's recovery pass
        marks it error rather than leaving it pulling for ever."""
        from datetime import datetime, timedelta, timezone

        from spark_pulse.tools import deployment_records

        old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        deployment_records.upsert(
            {
                "id": "ghost-pull",
                "recipe_id": "qwen3-8b",
                "status": "pulling",
                "runtime": "native",
                "created_at": old,
            }
        )
        deployment_records.upsert(
            {
                "id": "ghost-start",
                "recipe_id": "qwen3-8b",
                "status": "starting",
                "runtime": "native",
                "created_at": old,
            }
        )
        deployment_records.upsert(
            {
                "id": "fresh-pull",
                "recipe_id": "qwen3-8b",
                "status": "pulling",
                "runtime": "native",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        with _one_service(docker):
            native.list_deployments(docker=docker)
        assert native.get_deployment("ghost-pull")["status"] == "error"
        assert native.get_deployment("ghost-start")["status"] == "error"
        assert "stopped before it finished" in (
            native.get_deployment("ghost-pull")["error_message"]
        )
        assert native.get_deployment("fresh-pull")["status"] == "pulling"

    def test_a_long_memory_gate_wait_is_not_abandonment(self, native, docker, records):
        from datetime import datetime, timedelta, timezone

        from spark_pulse.tools import deployment_records

        def stamped(seconds_ago: float) -> str:
            return (
                datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
            ).isoformat()

        deployment_records.upsert(
            {
                "id": "waiting",
                "recipe_id": "qwen3-8b",
                "status": "starting",
                "runtime": "native",
                "created_at": stamped(3600),
                "progress_at": stamped(200),  # inside 120 s + the 90 s gate wait
            }
        )
        deployment_records.upsert(
            {
                "id": "silent",
                "recipe_id": "qwen3-8b",
                "status": "starting",
                "runtime": "native",
                "created_at": stamped(3600),
                "progress_at": stamped(400),
            }
        )
        with _one_service(docker):
            native.list_deployments(docker=docker)
        assert native.get_deployment("waiting")["status"] == "starting"
        assert native.get_deployment("silent")["status"] == "error"

    def test_a_standby_never_settles_a_mid_creation_run(
        self, native, docker, records, monkeypatch
    ):
        from datetime import datetime, timedelta, timezone

        from spark_pulse.tools import deployment_records, leadership

        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        deployment_records.upsert(
            {
                "id": "theirs",
                "recipe_id": "qwen3-8b",
                "status": "pulling",
                "runtime": "native",
                "created_at": old,
            }
        )
        monkeypatch.setattr(leadership, "is_leader", lambda: False)
        with _one_service(docker):
            native.list_deployments(docker=docker)
        assert native.get_deployment("theirs")["status"] == "pulling"

    def test_a_readiness_watcher_stops_at_once_when_the_lease_is_lost(
        self, native, docker, records
    ):
        from spark_pulse.tools import leadership
        from spark_pulse.tools.backends.docker import lifecycle

        plan_obj = native.plan("qwen3-8b")
        calls: list[int] = []

        class Deposed:
            def get_container_status(self, name):
                calls.append(1)
                raise leadership.NotLeader("this control plane is not the leader")

        started = time.monotonic()
        with pytest.raises(leadership.NotLeader):
            lifecycle._wait_ready(lambda node: Deposed(), plan_obj, 30)
        assert time.monotonic() - started < 5
        assert len(calls) == 1

    def test_watch_does_not_overwrite_a_stopped_status(self, native, docker, records):
        """A readiness timeout after a deliberate stop is not a crash.

        The watcher waits on readiness on its own thread. If a stop settles the
        record while it waits, the timeout that follows must leave the record
        ``stopped`` — writing ``error`` over it would make an operator's own
        teardown read as a failure.
        """
        docker.client.images.add(native.plan("qwen3-8b").container.image)

        proceed = threading.Event()

        def _blocking_wait(*_a, **_kw):
            assert proceed.wait(timeout=5), "the watcher was never released"
            raise native.NativeRuntimeError("engine did not become ready")

        with _one_service(docker):
            with patch.object(
                docker_lifecycle, "_wait_ready", side_effect=_blocking_wait
            ):
                record = native.create_deployment("qwen3-8b")
                dep_id = record["id"]
                assert record["status"] == "starting"

                # Stop it while the watcher is parked on readiness.
                native.stop_deployment(dep_id, docker=docker)
                assert native.get_deployment(dep_id)["status"] == "stopped"

                # Release the watcher; its timeout must not overwrite "stopped".
                proceed.set()
                assert self._wait_until(
                    lambda: not any(
                        t.name == f"native-ready-{dep_id}"
                        for t in threading.enumerate()
                    )
                ), "the watcher thread never finished"

        settled = native.get_deployment(dep_id)
        assert settled["status"] == "stopped"
        assert settled.get("error_message") is None


class TestAllocatePort:
    def test_skips_taken_ports(self):
        first = nr.allocate_port()
        assert nr.allocate_port({first}) != first

    def test_raises_when_the_range_is_exhausted(self):
        start, end = config.default_port_range_start, config.default_port_range_end
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.allocate_port(set(range(start, end + 1)))
        assert "no free port" in str(exc.value)


# ── Container path rewriting ────────────────────────────────────────────────


class TestContainerPaths:
    def test_home_prefix_becomes_the_container_home(self):
        home = str(Path.home())
        assert nr._container_path(f"{home}/.cache/vllm") == "/home/spark/.cache/vllm"

    def test_absolute_paths_outside_home_are_kept(self):
        assert nr._container_path("/data/models") == "/data/models"


# ── Ranks ───────────────────────────────────────────────────────────────────


class JournalDocker(MockDockerService):
    """A per-node container service that writes down what it was asked to do.

    Each node gets its own client, so a container created on one node is not
    visible on another — which is what makes the ordering and teardown
    assertions below mean anything.
    """

    def __init__(self, journal: list, node: str = "", fail_on: str = ""):
        super().__init__(MockDockerClient())
        self.journal = journal
        self.node = node
        self.fail_on = fail_on
        self.unreachable = False

    def _note(self, verb: str, name: str) -> None:
        self.journal.append((verb, self.node, name))

    def _guard(self) -> None:
        if self.unreachable:
            raise SSHError(
                error_type=SSHErrorType.NETWORK,
                host=self.node,
                message="no route to host",
            )

    def run_container(self, **kwargs):
        self._note("run_container", kwargs["name"])
        self._guard()
        if self.fail_on and self.fail_on in kwargs["name"]:
            raise RuntimeError("the daemon said no")
        return super().run_container(**kwargs)

    def stop_container(self, name: str, timeout: int = 30) -> bool:
        self._note("stop_container", name)
        self._guard()
        return super().stop_container(name, timeout=timeout)

    def get_container_status(self, name: str):
        self._guard()
        return super().get_container_status(name)

    def list_managed_containers(self, labels=None):
        self._guard()
        return super().list_managed_containers(labels)

    def exec_in_container(
        self, container, command, detach=False, timeout=None, user=None
    ):
        self._note("exec_in_container", str(container))
        return super().exec_in_container(
            container, command, detach=detach, timeout=timeout, user=user
        )

    def copy_to_container(self, container, local_path, remote_path, timeout=120):
        # The first thing a *launch* does to a rank, which is what makes the
        # launch order observable as distinct from the creation order.
        self._note("copy_to_container", str(container))
        return super().copy_to_container(container, local_path, remote_path, timeout)


class Fleet:
    """One :class:`JournalDocker` per node address, resolved like the real thing."""

    def __init__(self, addresses: list[str], fail_on: str = ""):
        self.journal: list = []
        self.nodes = {
            address: JournalDocker(self.journal, address, fail_on=fail_on)
            for address in addresses
        }

    def services(self, address: str):
        return self.nodes[address]

    def verbs(self, verb: str) -> list[str]:
        return [name for kind, _node, name in self.journal if kind == verb]


NODES = ["10.0.0.1", "10.0.0.2", "10.0.0.3"]


@pytest.fixture(autouse=True)
def registered_nodes():
    """Enroll every address these tests deploy to.

    A plan above one node resolves its nodes through the registry, because
    that is where the per-machine fabric interface names live and NCCL
    pinning is find-or-fail. So a test that deploys to an address has to
    enroll it first, exactly as an operator would. It is autouse rather than
    opt-in on purpose: the size-one tests run with a populated registry too,
    which is how they show that a solo deployment does not read it.
    """
    for index, address in enumerate(NODES):
        tools.node_registry.add_node(
            name=f"fleet-{index}",
            address=address,
            ethernet_interface="eth0",
            infiniband_interfaces=("ib0", "ib1"),
        )
    yield


#: A two-node pair out of the same registry, for the tests that want two.
PAIR = NODES[:2]


@pytest.fixture
def fleet():
    return Fleet(NODES)


class TestSizeOneIsUnchanged:
    """The safety property: at one node the loop has length one.

    Every other test in this file is a size-one deployment driven through the
    unchanged public API, so the whole file is the regression suite. These add
    the two things that are specific to ranks existing at all.
    """

    def test_a_size_one_deploy_makes_exactly_the_calls_it_always_made(
        self, native, records
    ):
        journal: list = []
        docker = JournalDocker(journal)
        plan = native.plan("qwen3-8b")

        native.start(plan, docker=docker, wait=True)

        name = plan.container.name
        # Create the idle container, make the folder the script goes into
        # (an image need not have it), copy the script in, chmod it, exec it —
        # the pre-rank sequence. The serve-process liveness probe is not an
        # exec: the agent reads the daemon's process table (#354).
        assert journal == [
            ("run_container", "", name),
            ("exec_in_container", "", name),
            ("copy_to_container", "", name),
            ("exec_in_container", "", name),
            ("exec_in_container", "", name),
        ]

    def test_one_node_is_one_rank_on_this_machine(self, native, docker):
        plan = native.plan("qwen3-8b")

        record = native.start(plan, docker=docker, wait=True)

        assert len(plan.rank_plans) == 1
        assert plan.rank_plans[0].node == ""
        assert plan.rank_plans[0].is_head is True
        assert record["node_count"] == 1
        assert [r["rank"] for r in record["ranks"]] == [0]
        assert len(docker.client.containers.list(all=True)) == 1

    def test_the_scalar_container_name_is_rank_zeros(self, native, docker):
        plan = native.plan("qwen3-8b")
        record = native.start(plan, docker=docker, wait=True)

        # The alias every existing reader uses — the health router, the UI,
        # the upstream path — is rank zero's, by identity not by copy.
        assert plan.container is plan.rank_plans[0].container
        assert record["container_name"] == plan.rank_plans[0].container.name
        assert native.status(plan.deployment_id, docker=docker)["container_name"] == (
            plan.container.name
        )


class TestTheHubToken:
    """Where ``HF_TOKEN`` goes: rank zero's container, and nowhere else."""

    TOKEN = "hf_do_not_leak_0123456789"

    @pytest.fixture(autouse=True)
    def token(self):
        with patch.object(type(config), "hf_token", property(lambda _: self.TOKEN)):
            yield

    def test_rank_zero_is_handed_the_token(self, native):
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert plan.head.container.env["HF_TOKEN"] == self.TOKEN

    def test_a_peer_rank_is_not(self, native):
        """A peer loads the snapshot replication put there, as ``worker_env`` says."""
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert not any(
            key in plan.rank_plans[1].container.env
            for key in tools.models.TOKEN_ENV_KEYS
        )

    def test_the_serialised_plan_carries_no_token(self, native):
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        data = plan.to_dict()

        assert self.TOKEN not in json.dumps(data)
        assert data["container"]["env"]["HF_TOKEN"] == nr.REDACTED
        assert data["rank_plans"][0]["container"]["env"]["HF_TOKEN"] == nr.REDACTED

    def test_serialising_leaves_the_plan_itself_intact(self, native):
        """Nothing launches from the dict, so redacting it must not touch the object."""
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        plan.to_dict()

        assert plan.head.container.env["HF_TOKEN"] == self.TOKEN


class TestRedaction:
    @pytest.mark.parametrize(
        "name",
        [
            "HF_TOKEN",
            "HUGGING_FACE_HUB_TOKEN",
            "OPENAI_API_KEY",
            "AWS_ACCESS_KEY_ID",
            "DB_PASSWORD",
            "client_secret",
        ],
    )
    def test_a_credential_name_is_redacted(self, name):
        assert nr.redact_env({name: "v"}) == {name: nr.REDACTED}

    @pytest.mark.parametrize(
        "name", ["NCCL_IB_HCA", "HF_HOME", "VLLM_HOST_IP", "NCCL_SOCKET_IFNAME"]
    )
    def test_an_ordinary_name_is_kept(self, name):
        assert nr.redact_env({name: "v"}) == {name: "v"}

    def test_a_script_export_is_redacted_and_the_rest_kept(self):
        script = (
            "#!/usr/bin/env bash\n"
            'export HF_TOKEN="hf_secret"\n'
            'export NCCL_IB_HCA="rocep1s0f0"\n'
            "vllm serve m --api-key-file /x\n"
        )

        out = nr.redact_script(script)

        assert "hf_secret" not in out
        assert f'export HF_TOKEN="{nr.REDACTED}"' in out
        assert 'export NCCL_IB_HCA="rocep1s0f0"' in out
        assert "vllm serve m --api-key-file /x" in out


class TestRankNaming:
    def test_a_rank_container_carries_deployment_rank_and_generation(self, native):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        assert [r.container.name for r in plan.rank_plans] == [
            "spark-pulse-dep1-r0-g1",
            "spark-pulse-dep1-r1-g1",
            "spark-pulse-dep1-r2-g1",
        ]

    def test_identity_labels_are_applied_last(self, native):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        labels = plan.rank_plans[2].container.labels
        assert labels[DEPLOYMENT_LABEL] == "dep1"
        assert labels[GENERATION_LABEL] == "1"
        assert labels[RANK_LABEL] == "2"
        assert labels[WORLD_SIZE_LABEL] == "3"
        # Identity is merged after the metadata block, so nothing can shadow it.
        keys = list(labels)
        assert keys.index(DEPLOYMENT_LABEL) < keys.index(GENERATION_LABEL)
        assert labels[MANAGED_LABEL] == "true"

    def test_the_started_container_really_carries_the_identity(self, native, fleet):
        """The labels have to survive the container service, not just the plan."""
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)

        container = fleet.nodes["10.0.0.3"].client.containers.get(
            "spark-pulse-dep1-r2-g1"
        )
        assert container.labels[DEPLOYMENT_LABEL] == "dep1"
        assert container.labels[GENERATION_LABEL] == "1"
        assert container.labels[RANK_LABEL] == "2"
        assert container.labels[WORLD_SIZE_LABEL] == "3"

    def test_only_rank_zero_publishes_the_api_port(self, native):
        with patch.object(
            type(config),
            "docker_overrides",
            property(lambda self: {"network_host": False}),
        ):
            plan = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        assert plan.rank_plans[0].container.port_mappings
        assert plan.rank_plans[1].container.port_mappings == []
        assert plan.rank_plans[2].container.port_mappings == []

    def test_each_rank_renders_its_own_script(self, native):
        plan = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)

        assert plan.rank_plans[0].script != plan.rank_plans[1].script
        assert "--node-rank 1" in plan.rank_plans[1].command
        assert plan.rank_plans[1].node == "10.0.0.2"

    def test_a_legacy_record_still_resolves_its_container(self, native):
        """Records written before ranks existed carry only the scalar name."""
        legacy = {"id": "old", "container_name": "spark-pulse-old"}
        assert native.rank_entries(legacy) == [
            {
                "rank": 0,
                "node": "",
                "host": "",
                "container_name": "spark-pulse-old",
                "is_head": True,
            }
        ]
        assert native.rank_entries({"id": "old"})[0]["container_name"] == (
            "spark-pulse-old"
        )


class TestMemoryBeforeLaunch:
    """``memory.compact_before_launch`` and ``memory.lazy_nccl_communicators``."""

    @contextmanager
    def _settings(self, **memory):
        with (
            patch.object(
                type(config),
                "memory_compact_before_launch",
                property(lambda self: bool(memory.get("compact"))),
            ),
            patch.object(
                type(config),
                "memory_lazy_nccl_communicators",
                property(lambda self: bool(memory.get("lazy"))),
            ),
        ):
            yield

    def _journal_compactions(self, fleet, raising=None):
        for address, node in fleet.nodes.items():
            original = node.compact_memory

            def compact(
                drop_caches=True, compact=True, timeout=None, _a=address, _o=original
            ):
                fleet.journal.append(("compact_memory", _a, ""))
                if raising and _a in raising:
                    raise raising[_a]
                return _o(drop_caches, compact)

            node.compact_memory = compact

    def _events(self):
        captured: list = []
        patcher = patch.object(
            docker_state,
            "publish_event",
            side_effect=lambda t, d, m="", meta=None: captured.append((t, m, meta)),
        )
        return captured, patcher

    def test_nothing_is_asked_of_a_node_while_the_setting_is_off(self, native, fleet):
        self._journal_compactions(fleet)
        plan = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="d1")
        with self._settings():
            native.start(plan, services=fleet.services, wait=True)
        assert fleet.verbs("compact_memory") == []
        assert plan.compact_before_launch is False

    def test_every_node_is_compacted_before_any_rank_is_launched(self, native, fleet):
        self._journal_compactions(fleet)
        captured, patcher = self._events()
        with self._settings(compact=True):
            plan = native.plan(
                "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="d1"
            )
            with patcher:
                record = native.start(plan, services=fleet.services, wait=True)

        assert record["status"] == "running"
        assert plan.compact_before_launch is True
        kinds = [kind for kind, _node, _name in fleet.journal]
        first_launch = kinds.index("copy_to_container")
        compactions = [i for i, kind in enumerate(kinds) if kind == "compact_memory"]
        assert len(compactions) == 3
        assert max(compactions) < first_launch
        messages = [m for t, m, _ in captured if "compact" in t.value]
        assert len(messages) == 3
        assert all("free in blocks of 2 MiB or more" in m for m in messages)
        assert all("→" in m for m in messages)

    def test_a_node_another_run_is_on_is_left_alone(self, native, fleet):
        self._journal_compactions(fleet)
        captured, patcher = self._events()
        other = {
            "id": "other",
            "name": "other",
            "status": "running",
            "ranks": [{"node": "10.0.0.2"}],
        }
        with (
            self._settings(compact=True),
            patch("spark_pulse.tools.placement._load_records", return_value=[other]),
        ):
            plan = native.plan(
                "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="d1"
            )
            with patcher:
                native.start(plan, services=fleet.services, wait=True)

        asked = [node for kind, node, _ in fleet.journal if kind == "compact_memory"]
        assert sorted(asked) == ["10.0.0.1", "10.0.0.3"]
        assert any("another run is on this node" in m for _, m, _ in captured)

    def test_a_run_is_not_its_own_other_run(self, native, fleet):
        self._journal_compactions(fleet)
        own = {"id": "d1", "status": "starting", "ranks": [{"node": "10.0.0.1"}]}
        with (
            self._settings(compact=True),
            patch("spark_pulse.tools.placement._load_records", return_value=[own]),
        ):
            plan = native.plan(
                "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="d1"
            )
            native.start(plan, services=fleet.services, wait=True)
        assert len(fleet.verbs("compact_memory")) == 3

    def test_a_node_that_cannot_compact_never_fails_the_deploy(self, native, fleet):
        self._journal_compactions(
            fleet,
            raising={
                "10.0.0.1": RuntimeError("command carries no op"),
                "10.0.0.2": TimeoutError("timed out"),
            },
        )
        captured, patcher = self._events()
        with self._settings(compact=True):
            plan = native.plan(
                "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="d1"
            )
            with patcher:
                record = native.start(plan, services=fleet.services, wait=True)

        assert record["status"] == "running"
        messages = [m for t, m, _ in captured if "compact" in t.value]
        assert any("agent is too old" in m for m in messages)
        assert any("timed out" in m for m in messages)

    def test_a_missing_sudo_rule_is_named_with_its_remedy(self):
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.tools.backends.docker import compaction

        result = pb.MemoryCompaction(
            compacted=False, detail="drop_caches: sudo rule missing; reinstall"
        )
        message, meta = compaction.describe("spark-02", result)
        # Neither path is there: the remedy is the helper, found by the doctor.
        assert "privileged helper" in message
        assert "doctor" in message
        assert meta["compacted"] is False

    def test_lazy_nccl_is_set_on_every_rank_of_a_multi_node_run(self, native):
        with self._settings(lazy=True):
            plan = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        for rank in plan.rank_plans:
            assert rank.container.env["TORCH_DIST_USE_NCCL2"] == "0"

    def test_lazy_nccl_is_not_set_on_one_node_or_when_off(self, native):
        with self._settings(lazy=True):
            solo = native.plan("qwen3-8b")
        assert "TORCH_DIST_USE_NCCL2" not in solo.container.env
        with self._settings():
            multi = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        assert "TORCH_DIST_USE_NCCL2" not in multi.container.env

    def test_the_lazy_switch_is_not_part_of_what_the_run_is(self, native):
        with self._settings(lazy=True):
            on = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        with self._settings():
            off = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        assert on.intent_hash == off.intent_hash


class TestStartOrder:
    def test_every_container_exists_before_any_rank_is_launched(self, native, fleet):
        """Upstream's two phases: create them all, then run the command.

        ``launch-cluster.sh`` starts the head container (line 1097) and each
        worker container (1106), applies the mods to all of them (1111-1121),
        and only then execs the serve command (1201-1242). Interleaving the
        two would have rank one already at the rendezvous while rank zero's
        image turns out to be missing.
        """
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        record = native.start(plan, services=fleet.services, wait=True)

        assert record["status"] == "running"
        kinds = [kind for kind, _node, _name in fleet.journal]
        assert kinds.index("copy_to_container") > max(
            index for index, kind in enumerate(kinds) if kind == "run_container"
        )

    def test_workers_are_launched_first_and_rank_zero_last(self, native, fleet):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        record = native.start(plan, services=fleet.services, wait=True)

        assert record["status"] == "running"
        # Containers are created head-first, exactly as upstream runs them.
        assert fleet.verbs("run_container") == [
            "spark-pulse-dep1-r0-g1",
            "spark-pulse-dep1-r1-g1",
            "spark-pulse-dep1-r2-g1",
        ]
        # The serve command is the other way round: the workers block on the
        # rendezvous, so rank zero must be the last thing to join it.
        assert fleet.verbs("copy_to_container") == [
            "spark-pulse-dep1-r2-g1",
            "spark-pulse-dep1-r1-g1",
            "spark-pulse-dep1-r0-g1",
        ]

    def test_every_rank_runs_as_the_operator_and_sets_up_as_root(self, native, fleet):
        """The two halves of a deploy, and why they differ.

        The container — and so the engine exec that inherits it — runs as the
        operator, because what it writes into the bind-mounted Hugging Face
        cache has to stay readable and lockable by the control plane. The
        setup around it still runs as root: a mod patches the image's own
        root-owned workspace, and the launch script arrives owned by root
        because the daemon wrote it.
        """
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)

        expected = f"{os.geteuid()}:{os.getegid()}"
        for rank, node in enumerate(NODES):
            client = fleet.nodes[node].client
            container = client.containers.get(f"spark-pulse-dep1-r{rank}-g1")
            assert container.user == expected
            users = dict(container.executed_as)
            assert users[f"chmod 0755 {nr.SCRIPT_PATH}"] == "root"
            # The engine itself: no user asked for, so the container's.
            launch = next(
                user for command, user in container.executed_as if "bash " in command
            )
            assert launch == ""

    def test_the_script_folder_is_made_before_the_script_is_copied(self, native, fleet):
        """An image need not have the folder the launch script is copied into.

        ``docker cp`` fails on a missing parent, and ``vllm/vllm-openai`` has
        no ``/workspace``: the deploy died with "could not copy the launch
        script". So the folder is made first, as root, on every rank.
        """
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)

        folder = os.path.dirname(nr.SCRIPT_PATH)
        for rank, node in enumerate(NODES):
            client = fleet.nodes[node].client
            container = client.containers.get(f"spark-pulse-dep1-r{rank}-g1")
            commands = [command for command, _ in container.executed_as]
            assert dict(container.executed_as)[f"mkdir -p {folder}"] == "root"
            assert commands.index(f"mkdir -p {folder}") < commands.index(
                f"chmod 0755 {nr.SCRIPT_PATH}"
            )

    def test_each_rank_lands_on_its_own_node(self, native, fleet):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)

        for rank, address in enumerate(NODES):
            names = [c.name for c in fleet.nodes[address].client.containers.list(True)]
            assert names == [f"spark-pulse-dep1-r{rank}-g1"]

    def test_rank_zero_is_stopped_first(self, native, fleet):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)
        fleet.journal.clear()

        native.stop_deployment("dep1", services=fleet.services)

        # Head first, so the rendezvous collapses instead of leaving the
        # workers in a ten-minute collective timeout.
        assert fleet.verbs("stop_container") == [
            "spark-pulse-dep1-r0-g1",
            "spark-pulse-dep1-r1-g1",
            "spark-pulse-dep1-r2-g1",
        ]


class TestGangFailure:
    def test_one_rank_failing_tears_the_rest_down(self, native, records):
        fleet = Fleet(NODES, fail_on="-r1-")
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        record = native.start(plan, services=fleet.services, wait=True)

        assert record["status"] == "error"
        assert "rank 1 of 3" in record["error_message"]
        assert "torn down" in record["error_message"]
        # Rank 0 was already up when rank 1 failed; it must not survive.
        for address in NODES:
            assert fleet.nodes[address].client.containers.list(all=True) == []
        assert "spark-pulse-dep1-r0-g1" in fleet.verbs("stop_container")
        # And nothing was ever launched: the failure happened while the
        # containers were still idle, which is the whole point of creating
        # them all before running the serve command in any of them.
        assert fleet.verbs("copy_to_container") == []

    def test_the_failed_rank_leaves_no_partial_state(self, native, records):
        fleet = Fleet(NODES, fail_on="-r1-")
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        native.start(plan, services=fleet.services, wait=True)

        # No per-rank restart: the model is sharded across exactly these
        # ranks, so there is nothing to keep half of.
        assert fleet.verbs("run_container").count("spark-pulse-dep1-r1-g1") == 1


class TestGenerations:
    def _running(self, native, fleet, dep_id="dep1"):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id=dep_id
        )
        native.start(plan, services=fleet.services, wait=True)
        return plan

    def test_a_second_attempt_gets_the_next_generation(self, native, fleet):
        self._running(native, fleet)

        again = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        assert again.generation == 2
        assert again.container.name == "spark-pulse-dep1-r0-g2"

    def test_a_name_from_an_old_generation_is_reaped(self, native, fleet):
        self._running(native, fleet)
        again = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        fleet.journal.clear()

        native.start(again, services=fleet.services, wait=True)

        assert "spark-pulse-dep1-r0-g1" in fleet.verbs("stop_container")
        for address in NODES:
            live = [c.name for c in fleet.nodes[address].client.containers.list(True)]
            assert all("-g1" not in name for name in live)

    def test_the_old_generation_is_gone_before_the_new_one_is_created(
        self, native, fleet
    ):
        self._running(native, fleet)
        again = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        fleet.journal.clear()

        native.start(again, services=fleet.services, wait=True)

        stops = [
            i for i, (v, _n, name) in enumerate(fleet.journal) if v == "stop_container"
        ]
        creates = [
            i
            for i, (v, _n, name) in enumerate(fleet.journal)
            if v == "run_container" and "-g2" in name
        ]
        assert stops and creates
        assert max(stops) < min(creates)

    @pytest.mark.usefixtures("runs_take_no_memory")
    def test_another_deployments_containers_are_never_touched(self, native, fleet):
        """Reaping is scoped by the deployment label, not by the name prefix."""
        self._running(native, fleet, dep_id="dep1")
        self._running(native, fleet, dep_id="dep2")
        fleet.journal.clear()

        again = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(again, services=fleet.services, wait=True)

        assert all("dep2" not in name for name in fleet.verbs("stop_container"))
        live = [c.name for c in fleet.nodes[NODES[0]].client.containers.list(True)]
        assert "spark-pulse-dep2-r0-g1" in live

    def test_a_leftover_that_will_not_go_away_fails_the_deploy(self, native, fleet):
        self._running(native, fleet)
        again = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )

        with patch.object(docker_lifecycle, "_confirm_gone", return_value=False):
            record = native.start(again, services=fleet.services, wait=True)

        assert record["status"] == "error"
        assert "did not go away" in record["error_message"]
        # Nothing of the new generation was created.
        for address in NODES:
            live = [c.name for c in fleet.nodes[address].client.containers.list(True)]
            assert all("-g2" not in name for name in live)


class TestOrphans:
    def _running(self, native, fleet):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)
        return plan

    def test_an_unreachable_node_leaves_an_outstanding_orphan(self, native, fleet):
        plan = self._running(native, fleet)
        fleet.nodes["10.0.0.3"].unreachable = True

        record = native.stop_deployment("dep1", services=fleet.services)

        assert record["status"] == "stopped"
        assert [o["rank"] for o in record["orphans"]] == [2]
        assert record["orphans"][0]["node"] == "10.0.0.3"
        assert record["orphans"][0]["container_name"] == "spark-pulse-dep1-r2-g1"
        assert plan.port

    def test_a_stop_that_runs_past_its_deadline_is_unknown_and_clears_later(
        self, native, fleet
    ):
        from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason

        plan = self._running(native, fleet)
        slow = fleet.nodes["10.0.0.3"]

        def too_slow(name, timeout=30):
            raise NodeUnreachable(
                "n3", UnreachableReason.TIMED_OUT, "no result within 48s"
            )

        with patch.object(slow, "stop_container", too_slow):
            record = native.stop_deployment("dep1", services=fleet.services)

        reason = record["orphans"][0]["reason"]
        assert reason == "the stop did not finish in time; it is checked again"
        assert "could not be reached" not in reason
        assert plan.port in nr._ports_in_use()["10.0.0.3"]

        # The stop finished on the node after all: the sweep sees it gone.
        slow.client.containers.remove_container("spark-pulse-dep1-r2-g1")
        assert native.sweep_orphans("dep1", services=fleet.services) == 1
        assert native.get_deployment("dep1")["orphans"] == []
        assert plan.port not in nr._ports_in_use().get("10.0.0.3", {})

    def test_an_orphans_ports_stay_held(self, native, fleet):
        plan = self._running(native, fleet)
        fleet.nodes["10.0.0.3"].unreachable = True
        native.stop_deployment("dep1", services=fleet.services)

        # Stopped, but not released: nothing has confirmed rank 2 is gone, and
        # handing its port out again is the orphan bug this design refuses.
        # Held on the orphan's node, which is the one nothing has confirmed.
        assert plan.port in nr._ports_in_use()["10.0.0.3"]

    def test_ports_are_released_once_the_node_answers(self, native, fleet):
        plan = self._running(native, fleet)
        fleet.nodes["10.0.0.3"].unreachable = True
        native.stop_deployment("dep1", services=fleet.services)

        fleet.nodes["10.0.0.3"].unreachable = False
        fleet.nodes["10.0.0.3"].client.containers.remove_container(
            "spark-pulse-dep1-r2-g1"
        )
        cleared = native.sweep_orphans("dep1", services=fleet.services)

        assert cleared == 1
        assert native.get_deployment("dep1")["orphans"] == []
        assert plan.port not in nr._ports_in_use().get("10.0.0.3", {})

    def test_listing_sweeps_orphans_with_the_real_resolver(self, native, fleet):
        """The sweep runs off the node resolver, never off one passed service.

        Asking this machine's daemon about a container on another node answers
        "missing", which would free the ports on nothing but our own
        ignorance.
        """
        self._running(native, fleet)
        fleet.nodes["10.0.0.3"].unreachable = True
        native.stop_deployment("dep1", services=fleet.services)

        with patch.object(docker_lifecycle, "sweep_orphans") as swept:
            native.list_deployments(docker=fleet.nodes[NODES[0]])
        swept.assert_not_called()

        with patch.object(docker_lifecycle, "sweep_orphans") as swept:
            native.list_deployments()
        swept.assert_called_once_with()

    def test_a_deployment_with_orphans_is_not_dropped(self, native, fleet, records):
        self._running(native, fleet)
        fleet.nodes["10.0.0.3"].unreachable = True

        assert native.delete_deployment("dep1", services=fleet.services) is False
        assert native.get_deployment("dep1") is not None

    def test_a_container_still_present_after_a_stop_is_an_orphan(self, native, fleet):
        self._running(native, fleet)

        with patch.object(docker_lifecycle, "_confirm_gone", return_value=False):
            record = native.stop_deployment("dep1", services=fleet.services)

        assert [o["rank"] for o in record["orphans"]] == [0, 1, 2]
        assert "still present" in record["orphans"][0]["reason"]


class TestPerRankReads:
    def _running(self, native, fleet):
        plan = native.plan(
            "qwen3-8b-tp3", nodes=NODES, solo=False, deployment_id="dep1"
        )
        native.start(plan, services=fleet.services, wait=True)
        return plan

    def test_logs_default_to_rank_zero(self, native, fleet):
        self._running(native, fleet)
        assert "spark-pulse-dep1-r0-g1" in native.get_logs(
            "dep1", 50, services=fleet.services
        )

    def test_logs_can_name_a_rank(self, native, fleet):
        self._running(native, fleet)
        assert "spark-pulse-dep1-r2-g1" in native.get_logs(
            "dep1", 50, rank=2, services=fleet.services
        )

    def test_logs_for_a_rank_that_does_not_exist(self, native, fleet):
        self._running(native, fleet)
        assert "no rank 9" in native.get_logs(
            "dep1", 50, rank=9, services=fleet.services
        )

    def test_status_reports_every_rank(self, native, fleet):
        self._running(native, fleet)

        state = native.status("dep1", services=fleet.services)

        assert [r["rank"] for r in state["ranks"]] == [0, 1, 2]
        assert all(r["container"]["running"] for r in state["ranks"])
        # The scalar stays rank zero's for readers that predate ranks.
        assert state["container"] == state["ranks"][0]["container"]

    def test_an_unreachable_rank_reads_as_unknown_not_dead(self, native, fleet):
        self._running(native, fleet)
        fleet.nodes["10.0.0.2"].unreachable = True

        state = native.status("dep1", services=fleet.services)

        assert state["ranks"][1]["container"]["status"] == "unknown"
        assert state["status"] == "running"

    def test_listing_does_not_stop_a_deployment_on_a_node_it_cannot_see(
        self, native, fleet, docker
    ):
        self._running(native, fleet)

        # ``docker`` here is this machine's service and holds none of the
        # gang's containers. Marking the deployment stopped on that silence
        # would be releasing on inference.
        listed = native.list_deployments(docker=docker)

        assert [d["status"] for d in listed if d["id"] == "dep1"] == ["running"]


class TestADeletedDeploymentStaysDeleted:
    """A record must not come back after a successful delete.

    Every write to the record file is atomic, which is a different guarantee
    from the one that was missing. Two threads that each *load, change, save*
    still lose one of the changes, because the second writes back a list it
    read before the first landed — and a deploy runs its pull on a background
    thread that updates the record while the API thread can delete it.

    The zombie that leaves has no container behind it, holds its port, and is
    listed in the UI until somebody notices and deletes it a second time.
    """

    def test_an_update_racing_a_delete_does_not_resurrect_the_record(
        self, native, docker, records
    ):
        plan_obj = native.plan("qwen3-8b")
        dep_id = plan_obj.deployment_id
        nr.persist_planned_record(plan_obj, "pulling")
        assert nr.get_deployment(dep_id) is not None

        loaded = threading.Event()
        delete_began = threading.Event()
        writer: list[threading.Thread] = []
        real_save = nr._save_records

        def save_pausing_only_the_writer(records_to_save):
            """Hold the writer between its load and its save, nobody else.

            That gap is the whole bug: in the real path it is however long it
            takes to format a status update while an image downloads.
            """
            if writer and threading.current_thread() is writer[0]:
                loaded.set()
                delete_began.wait(timeout=5)
                time.sleep(0.2)
            real_save(records_to_save)

        with patch.object(
            docker_state, "_save_records", side_effect=save_pausing_only_the_writer
        ):
            thread = threading.Thread(
                target=lambda: nr._update_record(dep_id, status="pulling"),
                name="stale-writer",
                daemon=True,
            )
            writer.append(thread)
            thread.start()

            assert loaded.wait(timeout=5), "the writer never reached its save"
            delete_began.set()
            removed = nr.delete_deployment(dep_id, docker=docker)
            thread.join(timeout=5)

        assert removed is True
        assert nr.get_deployment(dep_id) is None, (
            "a record deleted while a background thread held a stale copy came "
            "back from the dead"
        )


class TestLlamaCppModelSource:
    """Where llama.cpp's bytes come from, decided before the deploy.

    ``-hf`` makes ``llama-server`` fetch the GGUF itself, into a cache of its
    own, beside the copy the control plane downloaded to satisfy its own
    catalogue check and then replicated to every node. So the plan asks the
    node that will load the model whether it already holds the file, and
    renders ``-m`` when it does. The fallback is never a refusal: it is the
    old command plus a warning saying what it will cost.
    """

    def node(self, files: list[tuple[str, int]] | None):
        """A resolver for one simulated node holding ``files``, or nothing."""
        service = MockDockerService(MockDockerClient())
        service.snapshots = (
            {} if files is None else {GGUF_REPO: {GGUF_REV: list(files)}}
        )
        return lambda _address: service

    def test_a_snapshot_the_node_holds_is_served_as_a_path(self, native):
        plan = native.plan("bonsai-gguf", services=self.node(ONE_GGUF))

        assert plan.launch_command.startswith(f"llama-server --metrics -m {GGUF_FILE}")
        assert plan.model_source == "hf-cache"
        assert plan.model_path == GGUF_FILE
        assert plan.rank_plans[0].model_source == "hf-cache"
        assert plan.rank_plans[0].model_path == GGUF_FILE
        assert [w for w in plan.warnings if "download its own copy" in w] == []

    def test_the_path_is_the_cache_as_the_container_sees_it(self, native):
        """Composed from the host path relative to HF_HOME, which is the one
        thing the mount guarantees — not by reassembling the hub layout."""
        plan = native.plan("bonsai-gguf", services=self.node(ONE_GGUF))

        assert plan.model_path.startswith("/home/spark/.cache/huggingface/hub/")
        assert plan.model_path.endswith("/snapshots/abc123def456/bonsai-q4.gguf")

    def test_the_recipes_hf_file_selects_and_is_then_dropped(self, native):
        """It named the packing; leaving it in would send llama-server back to
        the hub for the file it was just handed."""
        plan = native.plan("bonsai-gguf-q8", services=self.node(MANY_GGUF))

        assert plan.launch_command.endswith(
            "/bonsai-q8.gguf --host 0.0.0.0 --port 8080"
        )
        assert "--hf-file" not in plan.launch_command
        assert plan.model_source == "hf-cache"

    def test_the_plan_says_which_files_a_download_needs(self, native):
        """What a scheduled download is narrowed to (#208): the selected
        packing, not the whole repository."""
        selected = native.plan("bonsai-gguf-q8", services=self.node(MANY_GGUF))
        assert selected.model_patterns == ["bonsai-q8.gguf", "*/bonsai-q8.gguf"]
        assert selected.to_dict()["model_patterns"] == selected.model_patterns
        # Without a selector there is nothing to narrow to.
        unselected = native.plan("bonsai-gguf", services=self.node(MANY_GGUF))
        assert unselected.model_patterns == []

    def test_a_node_without_the_file_keeps_hf_and_the_plan_says_why(self, native):
        plan = native.plan("bonsai-gguf-q8", services=self.node(None))

        assert f"-hf {GGUF_MODEL}" in plan.launch_command
        assert "--hf-file bonsai-q8.gguf" in plan.launch_command
        assert plan.model_source == "engine-download"
        assert plan.model_path == ""
        warning = next(w for w in plan.warnings if "download its own copy" in w)
        assert "does not hold" in warning

    def test_several_ggufs_and_no_selector_is_llama_cpps_choice_and_warns(self, native):
        plan = native.plan("bonsai-gguf", services=self.node(MANY_GGUF))

        assert f"-hf {GGUF_MODEL}" in plan.launch_command
        assert plan.model_source == "engine-download"
        warning = next(w for w in plan.warnings if "download its own copy" in w)
        assert "--hf-file" in warning

    def test_only_rank_zero_of_a_hub_fetching_engine_carries_the_blob_switch(
        self, native
    ):
        """Rank zero is the one that fetches, and only vLLM and SGLang fetch
        through huggingface_hub; llama.cpp has its own downloader (#296)."""
        solo = native.plan("qwen3-8b")
        assert solo.container.env["HF_HUB_DISABLE_SHARED_BLOBS"] == "1"

        sglang = native.plan("generic", engine="sglang")
        assert sglang.container.env["HF_HUB_DISABLE_SHARED_BLOBS"] == "1"

        # Not only vLLM and SGLang: any engine but llama.cpp (#296).
        other = native.plan("generic", engine="trtllm")
        assert other.container.env["HF_HUB_DISABLE_SHARED_BLOBS"] == "1"

        multi = native.plan("qwen3-8b-tp3", nodes=NODES, solo=False)
        env = [rank.container.env for rank in multi.rank_plans]
        assert len(env) > 1
        assert env[0]["HF_HUB_DISABLE_SHARED_BLOBS"] == "1"
        assert all("HF_HUB_DISABLE_SHARED_BLOBS" not in e for e in env[1:])

        llama = native.plan("bonsai-gguf-q8", services=self.node(None))
        assert llama.model_source == "engine-download"
        assert "HF_HUB_DISABLE_SHARED_BLOBS" not in llama.container.env

    def test_the_blob_switch_is_not_part_of_what_the_run_is(self, native):
        with_switch = native.plan("qwen3-8b")
        assert with_switch.container.env["HF_HUB_DISABLE_SHARED_BLOBS"] == "1"
        with patch.object(docker_planning, "_hub_switch_applies", return_value=False):
            without = native.plan("qwen3-8b")
        assert "HF_HUB_DISABLE_SHARED_BLOBS" not in without.container.env
        assert with_switch.intent_hash == without.intent_hash
        assert "HF_HUB_DISABLE_SHARED_BLOBS" not in json.dumps(with_switch.intent)

    def test_a_dangling_symlink_is_not_a_file(self, native):
        """A snapshot copied without its blobs lists every name and resolves
        none of them, which is the whole reason the node is asked to *list*."""

        def unresolved(_address):
            service = MockDockerService(MockDockerClient())
            service.snapshots = {GGUF_REPO: {GGUF_REV: list(ONE_GGUF)}}
            listing = service.list_snapshot(GGUF_REPO, GGUF_REV, False)
            for entry in listing.files:
                entry.resolved = False
            service.list_snapshot = lambda *a, **kw: listing
            return service

        plan = native.plan("bonsai-gguf", services=unresolved)

        assert plan.model_source == "engine-download"
        assert f"-hf {GGUF_MODEL}" in plan.launch_command

    def test_a_node_that_cannot_be_asked_falls_back_and_names_itself(self, native):
        """Unknown is not absent, and neither is a refusal: the deploy still
        plans, on the engine's own resolution, with the reason attached."""

        def unreachable(_address):
            raise RuntimeError("no agent for 10.0.0.9")

        plan = native.plan("bonsai-gguf", services=unreachable)

        assert plan.model_source == "engine-download"
        warning = next(w for w in plan.warnings if "could not ask" in w)
        assert "no agent for 10.0.0.9" in warning

    def test_a_model_that_is_not_in_the_catalogue_says_so_once(self, native):
        """`_resolve_model` has already warned; there is no snapshot to look
        inside and repeating it would add nothing."""
        plan = native.plan(
            "bonsai-gguf-missing",
            allow_missing_model=True,
            services=self.node(ONE_GGUF),
        )

        assert plan.model_present is False
        assert plan.model_source == "engine-download"
        assert [w for w in plan.warnings if "download its own copy" in w] == []

    def test_an_engine_that_takes_a_model_id_carries_no_source_at_all(self, native):
        """ "The engine read the cache" is not a choice anybody made, so vLLM's
        plan says nothing rather than saying hf-cache."""
        plan = native.plan("qwen3-8b", services=self.node(ONE_GGUF))

        assert plan.model_source == ""
        assert plan.model_path == ""
        assert plan.rank_plans[0].model_source == ""

    def test_only_the_rank_that_loads_the_model_carries_the_source(self, native):
        """An RPC worker runs ggml-rpc-server and loads nothing."""
        plan = native.plan(
            "bonsai-gguf",
            nodes=PAIR,
            solo=False,
            variant="prism",
            services=self.node(ONE_GGUF),
        )

        head, worker = plan.rank_plans
        assert head.model_source == "hf-cache" and head.model_path == GGUF_FILE
        assert worker.model_source == "" and worker.model_path == ""
        assert worker.command.startswith("ggml-rpc-server")


# ── A recipe's port is a preference; the caller's is a pin ──────────────────


def _live(record_id: str, name: str, port: int, nodes: list[str] | None = None):
    """A live record holding ``port`` on ``nodes`` (this machine when none)."""
    return {
        "id": record_id,
        "name": name,
        "status": "running",
        "port": port,
        "rendezvous_port": None,
        "nodes": nodes,
        "ranks": [
            {"rank": rank, "node": node, "container_name": f"c-{record_id}-{rank}"}
            for rank, node in enumerate(nodes or [""])
        ],
    }


@pytest.fixture
def sim_host():
    """The simulated host the planner asks, reset after every test."""
    import spark_pulse.mock.preflight as sim

    yield sim
    sim.reset()


class TestPortPreference:
    def test_a_free_preference_is_kept(self, native):
        plan = native.plan("qwen3-8b")

        assert plan.port == 8000
        assert not [w for w in plan.warnings if "port" in w]

    @pytest.mark.usefixtures("runs_take_no_memory")
    def test_a_preference_held_by_a_run_on_the_node_moves(self, native, docker):
        first = native.plan("qwen3-8b", name="first")
        native.start(first, docker=docker, wait=True)

        second = native.plan("qwen3-8b", name="second")

        start = config.default_port_range_start
        assert second.port == start
        assert f"port 8000 is held by run first; this run gets {start}" in (
            second.warnings
        )
        # The record, the launch and the readiness probe all carry the move.
        assert f"--port {start}" in second.launch_command
        assert second.readiness_url == f"http://127.0.0.1:{start}/v1/models"
        assert second.params["port"] == start
        record = native.start(second, docker=docker, wait=True)
        assert record["port"] == start

    def test_a_pinned_port_is_kept_even_when_held(self, native, docker):
        native.start(native.plan("qwen3-8b", name="first"), docker=docker, wait=True)

        pinned = native.plan("qwen3-8b", params={"port": 8000})

        # The pre-flight is what blocks it; the planner never moves a pin.
        assert pinned.port == 8000
        assert not [w for w in pinned.warnings if "this run gets" in w]

    def test_a_run_on_another_node_does_not_move_it(self, native):
        nr._save_records([_live("far", "far", 8000, ["10.0.0.3"])])

        assert native.plan("qwen3-8b").port == 8000
        assert native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False).port == 8000

    def test_a_run_on_one_of_its_nodes_moves_it(self, native):
        nr._save_records([_live("near", "near", 8000, ["10.0.0.2"])])

        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert plan.port == config.default_port_range_start
        assert any("held by run near" in w for w in plan.warnings)

    def test_ports_are_kept_per_node(self, native):
        nr._save_records(
            [
                _live("a", "solo-run", 8000),
                _live("b", "pair-run", 8001, PAIR),
                {**_live("c", "done", 8002, ["10.0.0.3"]), "status": "stopped"},
            ]
        )

        held = nr._ports_in_use()

        assert held[""] == {8000: "solo-run"}
        assert held["10.0.0.1"] == {8001: "pair-run"}
        assert held["10.0.0.2"] == {8001: "pair-run"}
        # A finished run with nothing outstanding holds nothing anywhere.
        assert "10.0.0.3" not in held

    def test_a_record_without_ranks_holds_on_its_nodes(self, native):
        record = {**_live("p", "planned", 8000, PAIR), "status": "pulling"}
        del record["ranks"]
        nr._save_records([record, {**_live("q", "here", 8001), "ranks": []}])

        held = nr._ports_in_use()

        assert held["10.0.0.1"] == {8000: "planned"}
        assert held[""] == {8001: "here"}

    def test_a_record_of_the_same_deployment_is_not_a_holder(self, native):
        nr._save_records([{**_live("dep9", "me", 8000), "status": "pending"}])

        assert native.plan("qwen3-8b", deployment_id="dep9").port == 8000

    def test_a_listener_the_node_reports_moves_it(self, native, sim_host):
        with patch.object(sim_host, "SIM_LISTENING_PORTS", (22, 8000)):
            plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert plan.port == config.default_port_range_start
        assert any(
            w.startswith("port 8000 is held by a process on fleet-0")
            for w in plan.warnings
        )

    def test_the_range_skips_listeners_too(self, native, sim_host):
        start = config.default_port_range_start
        with patch.object(sim_host, "SIM_LISTENING_PORTS", (8000, start)):
            plan = native.plan("qwen3-8b")

        assert plan.port == start + 1

    def test_an_unreachable_node_is_judged_by_the_records_and_says_so(
        self, native, sim_host
    ):
        sim_host.UNREACHABLE.add(PAIR[1])
        with patch.object(sim_host, "SIM_LISTENING_PORTS", (22,)):
            plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        # Nothing on record holds 8000, so it is kept — and the plan says the
        # node was not asked rather than calling it free.
        assert plan.port == 8000
        assert any(
            "could not list the ports in use on fleet-1" in w for w in plan.warnings
        )

    def test_an_unreachable_nodes_records_still_move_it(self, native, sim_host):
        sim_host.UNREACHABLE.add(PAIR[1])
        nr._save_records([_live("near", "near", 8000, [PAIR[1]])])

        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        assert plan.port == config.default_port_range_start
        assert any("held by run near" in w for w in plan.warnings)

    def test_a_probe_that_raises_is_not_an_answer(self, native):
        with patch.object(tools.preflight, "checker_for", side_effect=OSError("boom")):
            plan = native.plan("qwen3-8b")

        assert plan.port == 8000
        assert any(
            "could not list the ports" in w and "boom" in w for w in plan.warnings
        )

    def test_a_node_that_cannot_be_asked_is_not_an_answer(self, native):
        from spark_pulse.agent import checks as node_checks

        class Silent:
            def check(self, request):
                raise node_checks.NodeChecksUnavailable("its agent is not connected")

        with patch.object(tools.preflight, "checker_for", return_value=Silent()):
            plan = native.plan("qwen3-8b")

        assert any("its agent is not connected" in w for w in plan.warnings)

    def test_an_agent_too_old_to_know_the_op_says_to_update_it(self, native):
        from spark_pulse.agent import checks as node_checks

        class Old:
            def check(self, request):
                raise node_checks.NodeChecksUnavailable(
                    "command carries no op", outdated=True
                )

        with patch.object(tools.preflight, "checker_for", return_value=Old()):
            plan = native.plan("qwen3-8b")

        assert any(
            "command carries no op" in w and "update the agent" in w
            for w in plan.warnings
        )

    def test_sockets_the_agent_could_not_read_are_not_an_answer(self, native):
        from spark_pulse.agent import checks as node_checks

        class Blind:
            def check(self, request):
                return node_checks.NodeChecks(listening_read=False)

        with patch.object(tools.preflight, "checker_for", return_value=Blind()):
            plan = native.plan("qwen3-8b")

        assert any("could not read the listening sockets" in w for w in plan.warnings)

    def test_an_unreadable_registry_is_not_an_answer(self, native):
        with patch.object(tools.preflight, "targets_for", side_effect=OSError("db")):
            plan = native.plan("qwen3-8b")

        assert plan.port == 8000
        assert any("this machine (db)" in w for w in plan.warnings)

    def test_a_preference_on_the_rendezvous_port_moves(self, native):
        recipe = {
            **V1_RECIPE,
            "id": "on-rdzv",
            "defaults": {"port": 29501, "tensor_parallel": 1},
        }
        with patch.dict(RECIPES, {"on-rdzv": recipe}):
            plan = native.plan("on-rdzv")

        assert plan.port == config.default_port_range_start
        assert any("the engine's own rendezvous port" in w for w in plan.warnings)

    def test_a_pin_on_the_rendezvous_port_is_refused(self, native):
        with pytest.raises(native.NativeRuntimeError) as exc:
            native.plan("qwen3-8b", params={"port": 29501})
        assert "rendezvous port" in str(exc.value)

    def test_no_port_at_all_takes_the_range(self, native):
        plan = native.plan("qwen3-8b-noport")

        assert plan.port == config.default_port_range_start
        assert not [w for w in plan.warnings if "this run gets" in w]

    def test_the_planner_binds_no_local_socket(self):
        """Whether a port is free is the node's answer, never this machine's."""
        source = Path(nr.__file__).read_text(encoding="utf-8")
        assert "_port_free" not in source
        assert ".bind((" not in source


# ── Readiness is this run's server ──────────────────────────────────────────


class _Response:
    def __init__(self, status: int = 200, body: object = None):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _models(*ids: str) -> dict:
    return {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}


@contextmanager
def _real_probe(response):
    with (
        patch.object(tools, "is_simulation", return_value=False),
        patch("httpx.get", return_value=response) as get,
    ):
        yield get


class TestServedModel:
    def test_the_served_name_is_read_from_the_command(self):
        name = nr._served_model_name
        assert name("vllm serve m --served-model-name qwen") == "qwen"
        assert name("vllm serve m --served-model-name=qwen") == "qwen"
        assert name("vllm serve m --served-model-name a b") == "a"
        assert name("vllm serve m --served-model-name") == "m"
        assert name("vllm serve m --served-model-name --x") == "m"
        # Without the flag vLLM lists the model as it was handed — a path too.
        assert name("vllm serve /models/qwen --port 8000") == "/models/qwen"
        assert name("vllm serve --port 8000") == ""
        assert name("python -m sglang.launch_server --model-path m") == ""
        assert name("vllm serve m") == "m"
        assert name("vllm serve 'unbalanced") == ""

    def test_vllm_waits_for_the_model_id(self, native):
        plan = native.plan("qwen3-8b")
        assert plan.readiness_path == "/v1/models"
        assert plan.served_model == "Qwen/Qwen3-8B"

    def test_vllm_waits_for_the_served_name_when_one_is_given(self, native):
        plan = native.plan("qwen3-8b", extra_args=["--served-model-name", "qwen"])
        assert plan.served_model == "qwen"

    def test_a_v2_vllm_recipe_waits_for_the_model_it_renders(self, native):
        assert native.plan("generic", engine="vllm").served_model == "Qwen/Qwen3-8B"

    def test_a_template_serving_a_path_waits_for_the_path(self, native):
        """vLLM lists the model as handed; the recipe's id is not that name."""
        recipe = {
            **V1_RECIPE,
            "id": "by-path",
            "command": "vllm serve /models/qwen3-8b --port {port}",
        }
        with patch.dict(RECIPES, {"by-path": recipe}):
            assert native.plan("by-path").served_model == "/models/qwen3-8b"

    def test_an_engine_ready_on_health_names_nothing(self, native):
        assert native.plan("generic", engine="sglang").served_model == ""

    def test_the_record_carries_it(self, native, docker):
        record = native.start(native.plan("qwen3-8b"), docker=docker, wait=True)
        assert record["served_model"] == "Qwen/Qwen3-8B"


class TestProbeReadyNamesTheModel:
    URL = "http://127.0.0.1:8000/v1/models"

    def test_the_right_model_is_ready(self):
        with _real_probe(_Response(200, _models("Qwen/Qwen3-8B"))):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is True

    def test_another_model_on_the_port_is_not_ready(self):
        with _real_probe(_Response(200, _models("other/model"))):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is False

    def test_no_served_name_accepts_any_200(self):
        with _real_probe(_Response(200, _models("other/model"))):
            assert nr.probe_ready(self.URL) is True

    def test_a_body_that_is_not_a_listing_names_nobody(self):
        with _real_probe(_Response(200, ValueError("not json"))):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is True
        with _real_probe(_Response(200, {"status": "ok"})):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is True

    def test_an_error_status_is_not_ready(self):
        with _real_probe(_Response(503, _models("Qwen/Qwen3-8B"))):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is False

    def test_a_refused_connection_is_not_ready(self):
        with (
            patch.object(tools, "is_simulation", return_value=False),
            patch("httpx.get", side_effect=OSError("refused")),
        ):
            assert nr.probe_ready(self.URL, model="Qwen/Qwen3-8B") is False
            assert nr._models_answering(self.URL) is None

    def test_models_answering_reads_only_a_listing(self):
        with _real_probe(_Response(200, _models("a", "b"))):
            assert nr._models_answering(self.URL) == ["a", "b"]
        with _real_probe(_Response(404, None)):
            assert nr._models_answering(self.URL) is None
        # Simulation has no engine, so nothing answered for anybody.
        assert nr._models_answering(self.URL) is None

    def test_the_deadline_names_the_model_that_answered(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)

        with _real_probe(_Response(200, _models("other/model"))):
            message = nr._readiness_deadline_message(lambda _a: docker, plan, 5)

        assert "port 8000 answered for other/model, not Qwen/Qwen3-8B" in message

    def test_the_deadline_says_nothing_extra_when_ours_answered(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)

        with _real_probe(_Response(200, _models("Qwen/Qwen3-8B"))):
            message = nr._readiness_deadline_message(lambda _a: docker, plan, 5)

        assert "answered for" not in message

    def test_wait_ready_keeps_polling_past_another_model(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)

        with (
            _real_probe(_Response(200, _models("other/model"))) as get,
            patch.object(docker_lifecycle, "serve_process_alive", return_value=True),
        ):
            with pytest.raises(nr.NativeRuntimeError) as exc:
                nr._wait_ready(lambda _a: docker, plan, timeout=0.3, interval=0.05)

        assert get.call_count > 2
        assert "answered for other/model" in str(exc.value)


# ── Golden plans: what a deploy renders, pinned byte for byte ───────────────

#: Where the snapshots live. Each is the full serialised plan for one shape of
#: run, so a change to anything a deploy would render (a container field, a
#: mount, a rank, a warning) shows up as a diff here rather than on a node.
GOLDEN_DIR = Path(__file__).parent / "golden" / "plan"

#: Set to regenerate the snapshots instead of comparing against them. Never
#: set in CI: a regenerated snapshot is a change somebody has to read.
GOLDEN_UPDATE_ENV = "SPARK_PULSE_UPDATE_GOLDEN"

#: Stand-in for the home directory of whoever runs the suite, so a snapshot
#: does not carry the developer's username and passes in CI.
GOLDEN_HOME = "<HOME>"


def _golden_node(files: list[tuple[str, int]]):
    """One simulated node holding the GGUF snapshot ``files``."""
    service = MockDockerService(MockDockerClient())
    service.snapshots = {GGUF_REPO: {GGUF_REV: list(files)}}
    return lambda _address: service


#: One case per shape of run the backend split has to keep rendering exactly:
#: ``(name, plan() keyword arguments, services resolver or None)``.
GOLDEN_CASES = [
    ("vllm-solo", {"recipe_id": "qwen3-8b"}, None),
    (
        "vllm-pair",
        {"recipe_id": "qwen3-8b-tp2", "nodes": PAIR, "solo": False},
        None,
    ),
    ("sglang-solo", {"recipe_id": "generic", "engine": "sglang"}, None),
    (
        "llama-rpc-pair",
        {
            "recipe_id": "bonsai-gguf",
            "nodes": PAIR,
            "solo": False,
            "variant": "prism",
        },
        ONE_GGUF,
    ),
    ("vllm-embedding", {"recipe_id": "qwen3-embedding"}, None),
    ("vllm-omni-image", {"recipe_id": "flux2-klein-image"}, None),
    (
        "vllm-pinned-port",
        {"recipe_id": "qwen3-8b", "params": {"port": 9123}},
        None,
    ),
    ("llama-hf-cache", {"recipe_id": "bonsai-gguf-q8"}, MANY_GGUF),
    # The same runs on a workstation (#174): x86_64, a 12 GiB card of its own,
    # rootless Podman. The memory budget is the card's alone.
    ("vllm-solo-workstation", {"recipe_id": "qwen3-8b"}, None),
    ("llama-hf-cache-workstation", {"recipe_id": "bonsai-gguf-q8"}, MANY_GGUF),
]

#: Suffix of a case planned with every simulated node a workstation.
WORKSTATION_SUFFIX = "-workstation"


#: A token the golden plans are made with. It is fixed so the snapshots do
#: not depend on whether the person running the suite exported one, and it is
#: distinctive so the test can show it never reaches a serialised plan.
GOLDEN_HF_TOKEN = "hf_golden_token_must_never_appear"

#: The name a single-node plan gives this machine. ``NodeInfo.local()`` asks
#: ``socket.gethostname()``, so without a fixed answer a snapshot would record
#: whichever machine wrote it.
GOLDEN_HOSTNAME = "golden-host"

#: The plan's clock, which reaches the container labels as well as the plan.
_CREATED_AT_LABEL = re.compile(r'("spark-pulse\.created_at": )"[^"]*"')


@pytest.fixture
def golden_config(monkeypatch):
    """The bundled ``config.yaml`` alone, a known token and a known hostname.

    ``config._data`` is loaded at import from the developer's own
    ``settings.json`` as well, so without this a snapshot would record one
    machine's memory limit or port range and fail everywhere else.
    """
    import socket

    import yaml

    from spark_pulse import config as config_module

    monkeypatch.setattr(socket, "gethostname", lambda: GOLDEN_HOSTNAME)
    with open(config_module._CONFIG_PATH) as handle:
        defaults = yaml.safe_load(handle) or {}
    defaults["auth_enabled"] = False
    monkeypatch.setattr(config, "_raw", defaults)
    monkeypatch.setenv("HF_TOKEN", GOLDEN_HF_TOKEN)


def _golden_text(plan) -> str:
    """The plan as the snapshot stores it: stable keys, nothing per-machine.

    The plan's clock (``created_at``, and the label carrying it onto every
    container) is masked; the home directory is replaced wherever it appears,
    because every host path a plan mounts is derived from it.
    """
    data = plan.to_dict()
    data["created_at"] = "<CREATED_AT>"
    # Masked before sorting: a mount is keyed by its host path, so sorting
    # first would order the keys by wherever this machine keeps its home.
    text = json.dumps(data)
    text = _CREATED_AT_LABEL.sub(r'\1"<CREATED_AT>"', text)
    home = os.path.expanduser("~")
    if home and home != "/":
        text = text.replace(home, GOLDEN_HOME)
    return json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"


class TestGoldenPlans:
    """The deploy plan, pinned per shape of run.

    The backend split moves most of ``plan()``; every step of it must leave
    these byte-identical. To regenerate after a change that is meant to alter
    the plan, run this class with ``SPARK_PULSE_UPDATE_GOLDEN=1`` and read the
    diff before committing it.
    """

    @pytest.mark.parametrize(
        ("case", "kwargs", "files"),
        GOLDEN_CASES,
        ids=[case for case, _kwargs, _files in GOLDEN_CASES],
    )
    def test_the_plan_matches_its_snapshot(
        self, native, registry, golden_config, monkeypatch, case, kwargs, files
    ):
        if case.endswith(WORKSTATION_SUFFIX):
            monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "workstation")
            # The bundled specs name arm64 only; the published index carries
            # these images multi-arch, which is what a workstation pulls.
            for spec in registry.list():
                monkeypatch.setattr(spec, "arch", ["linux/arm64", "linux/amd64"])
        services = _golden_node(files) if files is not None else None
        plan = native.plan(**kwargs, deployment_id=f"golden-{case}", services=services)
        actual = _golden_text(plan)
        assert GOLDEN_HF_TOKEN not in actual
        path = GOLDEN_DIR / f"{case}.json"

        if os.environ.get(GOLDEN_UPDATE_ENV):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(actual)
            return

        missing = f"no snapshot for {case}; run with {GOLDEN_UPDATE_ENV}=1 to write it"
        assert path.exists(), missing
        assert actual == path.read_text(), (
            f"the {case} plan changed; if that is intended, regenerate with "
            f"{GOLDEN_UPDATE_ENV}=1 and review the diff"
        )

    def test_a_workstation_is_refused_an_arm64_only_image_before_the_pull(
        self, native, golden_config, monkeypatch
    ):
        """#174/#176: the x86_64 node is known, so the plan says no up front."""
        monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "workstation")
        with pytest.raises(nr.NativeRuntimeError, match="no build for linux/amd64"):
            native.plan("qwen3-8b", deployment_id="golden-refused")

    def test_every_snapshot_has_a_case(self):
        """A case that is removed takes its snapshot with it, or a stale file
        would sit in the tree looking like coverage."""
        cases = {case for case, _kwargs, _files in GOLDEN_CASES}
        on_disk = {path.stem for path in GOLDEN_DIR.glob("*.json")}
        assert on_disk <= cases, f"snapshots without a case: {on_disk - cases}"


# ── The intent and its realisation (#161) ───────────────────────────────────

#: Modules a run's intent must not import: everything that is about how a run
#: is executed rather than what it is.
NOT_IN_AN_INTENT = (
    "docker",
    "spark_pulse.tools.docker",
    "spark_pulse.tools.labels",
    "spark_pulse.tools.images",
    "spark_pulse.tools.registry",
    "spark_pulse.tools.native_runtime",
    "spark_pulse.tools.placement",
    "spark_pulse.tools.backends",
)


class TestRunIntent:
    def test_the_intent_imports_nothing_about_how_a_run_is_executed(self):
        import ast

        source = (
            Path(__file__).parent.parent / "spark_pulse" / "tools" / "intent.py"
        ).read_text(encoding="utf-8")
        imported = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
                imported.update(f"{node.module}.{a.name}" for a in node.names)
        leaked = sorted(
            name
            for name in imported
            for banned in NOT_IN_AN_INTENT
            if name == banned or name.startswith(banned + ".")
        )
        assert not leaked, f"tools/intent.py imports execution modules: {leaked}"

    def test_nothing_intent_reaches_by_import_executes_either(self):
        """The same rule, transitively, over the ``spark_pulse.tools`` modules
        ``intent.py`` imports (``node_choice`` is one of them, #277)."""
        import ast

        root = Path(__file__).parent.parent / "spark_pulse" / "tools"

        def imports_of(path):
            found = set()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and node.module:
                    found.add(node.module)
                    found.update(f"{node.module}.{a.name}" for a in node.names)
                elif isinstance(node, ast.Import):
                    found.update(a.name for a in node.names)
            return found

        def module_file(name):
            parts = name.split(".")
            if parts[:2] != ["spark_pulse", "tools"] or len(parts) != 3:
                return None
            path = root / f"{parts[2]}.py"
            return path if path.exists() else None

        def banned(name):
            return any(name == b or name.startswith(b + ".") for b in NOT_IN_AN_INTENT)

        seen: set[str] = set()
        queue = []
        for name in imports_of(root / "intent.py"):
            target = module_file(name)
            if target is not None and name not in seen:
                seen.add(name)
                queue.append(target)
        assert "spark_pulse.tools.node_choice" in seen
        leaks = []
        while queue:
            path = queue.pop()
            for name in imports_of(path):
                if banned(name):
                    leaks.append((path.name, name))
                target = module_file(name)
                if target is not None and name not in seen:
                    seen.add(name)
                    queue.append(target)
        assert not leaks, f"modules intent.py reaches import execution: {leaks}"

    def test_a_plan_is_its_intent_realised(self, native, registry):
        """plan() is resolve_intent() then realise(), nothing more."""
        from spark_pulse.tools.intent import resolve_intent

        intent = resolve_intent(
            "qwen3-8b", registry=docker_planning.get_registry(), deployment_id="same-id"
        )
        realised = nr.realise(intent)
        planned = nr.plan("qwen3-8b", deployment_id="same-id")
        # The golden normaliser masks only the creation time each plan stamps.
        assert _golden_text(realised) == _golden_text(planned)

    def test_the_intent_says_what_not_how(self, native, registry):
        from spark_pulse.tools.intent import resolve_intent

        intent = resolve_intent(
            "qwen3-8b", registry=docker_planning.get_registry(), params={"port": 9123}
        )
        assert intent.engine_name == "vllm"
        assert intent.port_pin == 9123
        assert intent.topology.size == 1
        # No container name, mount or label: those are the backend's.
        assert not any(
            hasattr(intent, attr) for attr in ("container", "mounts", "labels")
        )

    def test_a_pinned_reserved_port_is_refused_before_any_backend(
        self, native, registry
    ):
        from spark_pulse.tools.intent import resolve_intent

        engine = docker_planning.get_registry().engine("vllm", "default")
        rendezvous = engine.rendezvous_port()
        if not rendezvous:
            pytest.skip("this engine binds no rendezvous port")
        with pytest.raises(nr.NativeRuntimeError, match="rendezvous port"):
            resolve_intent(
                "qwen3-8b",
                registry=docker_planning.get_registry(),
                params={"port": rendezvous},
            )

    def test_the_docker_backend_realises_and_locates_through_the_runtime(
        self, native, registry
    ):
        from spark_pulse.tools.backends import DockerBackend
        from spark_pulse.tools.intent import resolve_intent

        intent = resolve_intent("qwen3-8b", registry=docker_planning.get_registry())
        backend = DockerBackend()
        plan = backend.realise(intent)
        assert plan.deployment_id == intent.deployment_id
        warnings: list[str] = []
        assert backend.model_location(intent, "", nr.rank_services(), warnings) == (
            plan.model_path,
            plan.model_source,
        )


class TestARunRecordsItsBackendAndIntent:
    """#162: what ran it, what it was, and a hash that says "same run"."""

    def _intent(self, **kwargs):
        from spark_pulse.tools.intent import resolve_intent

        return resolve_intent(
            "qwen3-8b", registry=docker_planning.get_registry(), **kwargs
        )

    def test_the_same_run_hashes_the_same_whatever_it_is_called(self, native, registry):
        one = self._intent(deployment_id="a", name="first")
        two = self._intent(deployment_id="b", name="second")
        assert one.intent_hash() == two.intent_hash()
        assert len(one.intent_hash()) == 64

    def test_a_recorded_runs_hash_is_the_one_it_always_had(self, native, registry):
        """A run hashed before the credential-name rule was widened keeps its
        hash. The rule of that time is written out here rather than imported,
        and the digest is not pinned: a recipe carries the path it was read
        from, which differs on every machine."""
        import hashlib

        old_rule = re.compile(
            r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|CREDENTIAL",
            re.IGNORECASE,
        )

        def as_it_was(value):
            if isinstance(value, dict):
                return {
                    k: nr.REDACTED if old_rule.search(str(k)) else as_it_was(v)
                    for k, v in value.items()
                }
            if isinstance(value, (list, tuple)):
                return [as_it_was(v) for v in value]
            return value

        intent = self._intent(extra_args=["--api-key", "X", "--max-num-seqs", "4"])
        # HF_TOKEN was covered by the old rule; NGC_KEY only by the wider one.
        env = {"HF_TOKEN": "hf_one", "NGC_KEY": "ngc_one", "PLAIN": "1"}
        intent.recipe = {**intent.recipe, "env": env}
        raw = intent._payload(lambda _name: False, shown=False)
        assert raw["recipe"]["env"] == env
        assert raw["extra_args"] == ["--api-key", "X", "--max-num-seqs", "4"]
        canonical = json.dumps(
            as_it_was(raw), sort_keys=True, separators=(",", ":"), default=str
        )
        assert intent.intent_hash() == hashlib.sha256(canonical.encode()).hexdigest()
        assert "X" not in intent.to_dict()["extra_args"]
        assert intent.to_dict()["recipe"]["env"]["NGC_KEY"] == nr.REDACTED

    def test_a_different_run_hashes_differently(self, native, registry):
        base = self._intent().intent_hash()
        assert self._intent(params={"port": 9123}).intent_hash() != base
        assert self._intent(extra_args=["--enforce-eager"]).intent_hash() != base

    def test_the_hash_is_over_canonical_json(self, native, registry):
        import hashlib

        intent = self._intent()
        canonical = json.dumps(
            intent.to_dict(), sort_keys=True, separators=(",", ":"), default=str
        )
        assert intent.intent_hash() == hashlib.sha256(canonical.encode()).hexdigest()

    def test_a_credential_in_the_recipe_is_redacted_and_not_hashed(
        self, native, registry
    ):
        intent = self._intent()
        before = intent.intent_hash()
        intent.recipe = {**intent.recipe, "env": {"HF_TOKEN": "hf_secret_one"}}
        first = intent.intent_hash()
        intent.recipe = {**intent.recipe, "env": {"HF_TOKEN": "hf_secret_two"}}
        assert "hf_secret" not in json.dumps(intent.to_dict())
        assert intent.to_dict()["recipe"]["env"]["HF_TOKEN"] == nr.REDACTED
        # A rotated token is the same run; adding one at all is a change.
        assert intent.intent_hash() == first != before

    def test_a_listing_annotation_is_not_part_of_the_intent(self, native, registry):
        intent = self._intent()
        before = intent.intent_hash()
        intent.recipe = {**intent.recipe, "engine_support": [{"engine": "x"}]}
        assert "engine_support" not in intent.to_dict()["recipe"]
        assert intent.intent_hash() == before

    def test_a_new_run_carries_all_three(self, native, registry):
        plan = native.plan("qwen3-8b")
        record = nr._record_from_plan(plan, "starting")
        assert record["backend"] == "docker"
        assert record["intent"] == plan.intent
        assert record["intent"]["recipe_id"] == "qwen3-8b"
        assert record["intent_hash"] == plan.intent_hash
        assert record["runtime"] == "native"  # the older note, unchanged

    def test_an_old_record_reads_back_on_docker_with_no_hash(self):
        deploy_dispatch = importlib.import_module("spark_pulse.tools.deploy_dispatch")

        old = {"id": "old", "status": "stopped", "runtime": "native"}
        served = deploy_dispatch._with_serves(old)
        assert served["backend"] == "docker"
        assert served["intent"] is None
        assert served["intent_hash"] is None
        assert "backend" not in old  # filled on the way out, not written back

    def test_a_recorded_backend_is_kept(self):
        deploy_dispatch = importlib.import_module("spark_pulse.tools.deploy_dispatch")

        served = deploy_dispatch._with_serves(
            {"id": "k", "backend": "kubernetes", "intent_hash": "abc"}
        )
        assert served["backend"] == "kubernetes"
        assert served["intent_hash"] == "abc"


class TestThePullProgressLine:
    """The lab's timeline read "…: 49.12233720868858%"."""

    def test_a_whole_percentage_and_how_much_has_moved(self):
        line = nr.pull_progress_message(
            "img@sha256:abc",
            {
                "percent": 49.12233720868858,
                "bytes_done": 4_123_000_000,
                "bytes_total": 8_400_000_000,
            },
        )
        assert line == "pulling img@sha256:abc: 49% (4.1 of 8.4 GB)"

    def test_an_unknown_total_says_what_has_moved(self):
        assert (
            nr.pull_progress_message("img", {"percent": 0, "bytes_done": 2_000_000_000})
            == "pulling img: 0% (2.0 GB)"
        )
        assert nr.pull_progress_message("img", {}) == "pulling img: 0%"


class TestTheErrorCarriesItsRootCause:
    """vLLM's last twenty lines are the API server's wrapper traceback.

    Seen on the cluster: an embedding run beside a chat model ended in
    ``RuntimeError: Engine core initialization failed. See root cause above``,
    and the container holding "above" was removed before anybody looked.
    """

    @staticmethod
    def _vllm_log(cause: str) -> str:
        noise = [f"(APIServer pid=1) INFO line {i}" for i in range(50)]
        core = [
            "(EngineCore pid=126) ERROR 11-23 20:45:40 [core.py:1100] "
            "EngineCore failed to start.",
            "(EngineCore pid=126) Traceback (most recent call last):",
            '(EngineCore pid=126)   File "/vllm/v1/worker/gpu_worker.py", line 1',
            f"(EngineCore pid=126) {cause}",
        ]
        wrapper = [
            '  File "/vllm/v1/engine/core_client.py", line 731, in __init__',
            "    with launch_core_engines(",
        ] * 10 + [
            "RuntimeError: Engine core initialization failed. See root cause "
            "above. Failed core proc(s): {}"
        ]
        return "\n".join(noise + core + wrapper)

    def test_the_engine_core_exception_is_put_above_the_tail(self):
        cause = (
            "ValueError: Free memory on device (11.2/121.63 GiB) on startup is "
            "less than desired GPU memory utilization (0.12, 14.6 GiB)"
        )
        excerpt = docker_lifecycle.error_excerpt(self._vllm_log(cause))

        lines = excerpt.splitlines()
        assert lines[0] == "Root cause:"
        assert any(cause in line for line in lines[1:4])
        assert lines[-1].startswith("RuntimeError: Engine core initialization")
        # The tail itself is still exactly the last twenty lines.
        assert len(lines[lines.index("…") + 1 :]) == docker_lifecycle.ERROR_LOG_LINES

    @staticmethod
    def _context_oom_log() -> str:
        early = [
            "(APIServer pid=1) WARNING 12-01 09:00:01 [utils.py:50] caught: "
            "ModuleNotFoundError: No module named 'torchcodec'",
            "ModuleNotFoundError: No module named 'torchcodec'",
        ]
        noise = [f"(APIServer pid=1) INFO line {i}" for i in range(50)]
        core = [
            "(EngineCore pid=126) Traceback (most recent call last):",
            "(EngineCore pid=126) RuntimeError: CUDA driver error: "
            "cuDevicePrimaryCtxRetain failed with CUDA_ERROR_OUT_OF_MEMORY",
        ]
        wrapper = ["    with launch_core_engines(", "  File x"] * 10 + [
            "RuntimeError: Engine core initialization failed. See root cause "
            "above. Failed core proc(s): {}"
        ]
        return "\n".join(early + noise + core + wrapper)

    def test_the_gpu_driver_finding_no_block_is_named_and_leads(self):
        excerpt = docker_lifecycle.error_excerpt(self._context_oom_log())

        lines = excerpt.splitlines()
        assert lines[0] == "Root cause:"
        assert "could not get memory for its context" in lines[1]
        assert "pieces too small" in lines[1]
        # What the engine said stays beneath the named cause.
        assert "cuDevicePrimaryCtxRetain failed" in "\n".join(lines[2:4])
        # The harmless import message does not stand in for it.
        assert "torchcodec" not in excerpt

    def test_an_import_failure_that_was_carried_on_from_loses_to_a_real_exception(
        self,
    ):
        log = "\n".join(
            ["ModuleNotFoundError: No module named 'torchcodec'"]
            + ["ValueError: Free memory on device is less than desired"]
            + [f"INFO {i}" for i in range(30)]
        )
        excerpt = docker_lifecycle.error_excerpt(log)

        assert excerpt.splitlines()[0] == "Root cause:"
        assert "ValueError: Free memory" in excerpt
        assert "torchcodec" not in excerpt

    def test_an_import_failure_is_the_cause_when_nothing_else_is(self):
        log = "\n".join(
            ["ModuleNotFoundError: No module named 'torchcodec'"]
            + [f"INFO {i}" for i in range(30)]
        )
        assert "torchcodec" in docker_lifecycle.error_excerpt(log).splitlines()[1]

    def test_the_named_cause_is_given_for_a_short_log_too(self):
        log = "cuDevicePrimaryCtxRetain: CUDA_ERROR_OUT_OF_MEMORY"
        assert "could not get memory for its context" in docker_lifecycle.error_excerpt(
            log
        )

    def test_two_unrelated_lines_far_apart_name_nothing(self):
        log = "\n".join(
            ["note: cuDevicePrimaryCtxRetain is slow on this driver"]
            + [f"INFO {i}" for i in range(40)]
            + ["a stray CUDA_ERROR_OUT_OF_MEMORY from another tool"]
            + ["ValueError: the real one"]
            + [f"INFO {i}" for i in range(25)]
        )
        excerpt = docker_lifecycle.error_excerpt(log)
        assert "could not get memory" not in excerpt
        assert "ValueError: the real one" in excerpt

    def test_the_last_exception_is_kept_even_when_it_is_a_missing_module(self):
        log = "\n".join(
            [
                "requests.exceptions.ConnectionError: HTTPSConnectionPool "
                "(retrying offline)",
                "Traceback (most recent call last):",
                "ModuleNotFoundError: No module named 'flashinfer'",
            ]
            + [f"INFO {i}" for i in range(30)]
        )
        excerpt = docker_lifecycle.error_excerpt(log)
        assert "No module named 'flashinfer'" in excerpt
        assert "ConnectionError" in excerpt
        assert excerpt.index("ConnectionError") < excerpt.index("flashinfer")

    def test_a_tail_that_holds_the_exception_comes_back_unchanged(self):
        log = "\n".join(
            [f"INFO {i}" for i in range(30)]
            + ["error: unknown argument: --bogus", "ValueError: no such flag"]
        )
        excerpt = docker_lifecycle.error_excerpt(log)

        assert "Root cause" not in excerpt
        assert excerpt == "\n".join(log.splitlines()[-20:])

    def test_a_short_log_is_returned_whole(self):
        log = "one\nTypeError: two\nthree"
        assert docker_lifecycle.error_excerpt(log) == log

    def test_traceback_frames_are_not_mistaken_for_causes(self):
        log = "\n".join(
            [
                '  File "/x/errors.py", line 3, in raise_error',
                "Traceback (most recent call last):",
                "    ^^^^^^^^^^^^^^^^^^^^^",
            ]
            + [f"INFO {i}" for i in range(25)]
        )
        assert "Root cause" not in docker_lifecycle.error_excerpt(log)

    def test_the_tail_reads_far_enough_back_to_find_it(self):
        calls = []

        class _Docker:
            def get_logs(self, name, tail):
                calls.append(tail)
                return "ValueError: the cause\n" + "\n".join(
                    f"INFO {i}" for i in range(40)
                )

        excerpt = docker_lifecycle._log_tail(_Docker(), "c")

        assert calls == [docker_lifecycle.ROOT_CAUSE_SCAN_LINES]
        assert excerpt.startswith("Root cause:\nValueError: the cause\n…\n")


GIB = 1024**3


class TestTheLaunchChecksMemoryAgain:
    """After the pull, before the engine: the gate in :mod:`memory_gate`.

    The case it exists for: an embedding run at 0.12 beside a 0.8 SGLang run,
    started straight after an 8 GB pull, died in vLLM's own free-memory check
    — and the same command started cleanly twenty minutes later.
    """

    def _short(self, free):
        memory = docker_lifecycle.tools.node_stats.NodeMemory(
            model="unified", total_bytes=130 * GIB, free_bytes=free, held={}
        )
        return patch.object(
            docker_lifecycle.tools.node_stats, "node_memory", return_value=memory
        )

    def test_a_node_short_of_memory_fails_before_any_container(self, native, docker):
        plan = native.plan("qwen3-8b", params={"gpu_memory_utilization": 0.5})
        with (
            self._short(20 * GIB),
            patch.object(type(config), "memory_launch_wait_seconds", 0),
        ):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "error"
        assert "not enough free memory" in record["error_message"]
        assert "0.50 of 130.0 GiB (65.0 GiB)" in record["error_message"]
        assert "20.0 GiB is free" in record["error_message"]
        assert "lower gpu_memory_utilization to 0.15" in record["error_message"]
        # Nothing was created: the gate runs before the containers are made.
        with pytest.raises(Exception):
            docker.client.containers.get(plan.container.name)

    def test_the_page_cache_is_dropped_before_it_gives_up(self, native, docker):
        plan = native.plan("qwen3-8b", params={"gpu_memory_utilization": 0.5})
        asked: list = []
        original = docker.compact_memory

        def compact(drop_caches=True, compact=True):
            asked.append((drop_caches, compact))
            return original(drop_caches, compact)

        with (
            self._short(20 * GIB),
            patch.object(docker, "compact_memory", side_effect=compact),
            patch.object(type(config), "memory_launch_wait_seconds", 0),
        ):
            native.start(plan, docker=docker, wait=True)

        # Nobody else is on the node, so it may compact as well.
        assert asked == [(True, True)]

    def test_enough_memory_launches_as_before(self, native, docker):
        plan = native.plan("qwen3-8b", params={"gpu_memory_utilization": 0.5})
        with self._short(100 * GIB):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"

    def test_the_check_can_be_turned_off(self, native, docker):
        plan = native.plan("qwen3-8b", params={"gpu_memory_utilization": 0.5})
        with (
            self._short(1 * GIB),
            patch.object(type(config), "memory_check_before_launch", False),
        ):
            record = native.start(plan, docker=docker, wait=True)

        assert record["status"] == "running"


class TestRankStopGrace:
    """A rank's keepalive ignores SIGTERM as PID 1, so ``docker stop`` always
    ran out its grace: a stop must not wait the old 30 seconds for nothing."""

    def test_teardown_and_reap_stop_with_the_short_grace(self):
        from spark_pulse.tools.backends.docker import lifecycle, state

        calls: list[tuple[str, object]] = []

        class Service:
            def stop_container(self, name, timeout=30):
                calls.append((name, timeout))
                return True

            def get_container_status(self, name):
                return {"status": "missing", "running": False}

            def get_logs(self, name, tail=200):
                return ""

        service = Service()
        lifecycle._teardown_entry(service, {"container_name": "spark-pulse-x-r0-g1"})
        lifecycle._reap(service, "spark-pulse-x-r0-g0", "node")
        assert state.RANK_STOP_SECONDS <= 5
        assert calls == [
            ("spark-pulse-x-r0-g1", state.RANK_STOP_SECONDS),
            ("spark-pulse-x-r0-g0", state.RANK_STOP_SECONDS),
        ]


# ── Copying the run's files to its nodes before it starts ───────────────────

docker_replication = importlib.import_module(
    "spark_pulse.tools.backends.docker.replication"
)

#: A second repository a recipe's ``downloads`` names beside its model.
EXTRA_REPO = "Qwen/Qwen3-8B-original"
V1_TP2_WITH_EXTRA = {
    **V1_TP2,
    "id": "qwen3-8b-tp2-extra",
    "downloads": [{"repo": EXTRA_REPO, "patterns": ["*.safetensors"]}],
}
MODEL_BYTES = 16_000_000_000


class NodeCopies:
    """What each node holds, and the copies that were asked for.

    Stands where ``tools.models`` answers presence and replicates: ``lacking``
    maps a repository to the nodes that are not verified, ``unasked`` to the
    nodes whose agent cannot be asked, and a copy that succeeds makes the node
    hold the repository. Each copy is written into the fleet's journal, so its
    place among the container calls can be read back.
    """

    def __init__(self, journal: list, lacking=None, unasked=None, failing=None):
        self.journal = journal
        self.lacking = {repo: set(nodes) for repo, nodes in (lacking or {}).items()}
        self.unasked = {repo: set(nodes) for repo, nodes in (unasked or {}).items()}
        self.failing = failing or {}
        self.asked: list[tuple[str, list[str]]] = []
        self.copied: list[tuple[str, list[str]]] = []
        self.hold: threading.Event | None = None
        self.began = threading.Event()

    def presence(self, repo, nodes, **_kwargs):
        self.asked.append((repo, list(nodes)))
        rows = []
        for node in nodes:
            absent = node in self.lacking.get(repo, ())
            error = (
                "agent is not connected" if node in self.unasked.get(repo, ()) else None
            )
            rows.append(
                {
                    "node": node,
                    "state": "absent" if absent or error else "verified",
                    "present": not (absent or error),
                    "bytes_expected": 0 if absent or error else MODEL_BYTES,
                    "error": error,
                }
            )
        return {
            "model": repo,
            "local": True,
            "local_state": "verified",
            "local_report": {"state": "verified", "bytes_expected": MODEL_BYTES},
            "nodes": rows,
        }

    def replicate(self, repo, nodes, **_kwargs):
        self.copied.append((repo, list(nodes)))
        self.journal.append(("replicate", ",".join(nodes), repo))
        self.began.set()
        if self.hold is not None:
            assert self.hold.wait(timeout=5), "the test never released the copy"
        results = []
        for node in nodes:
            error = self.failing.get((repo, node))
            if not error:
                self.lacking.get(repo, set()).discard(node)
            results.append(
                {
                    "node": node,
                    "ok": not error,
                    "error": error,
                    "bytes_done": 0 if error else MODEL_BYTES,
                    "bytes_total": MODEL_BYTES,
                    "skipped": False,
                    "transfer_via": "pull",
                    "warnings": [],
                }
            )
        return {"model": repo, "results": results, "ok": True, "warnings": []}

    @contextmanager
    def installed(self):
        with (
            patch.object(tools.models, "presence", side_effect=self.presence),
            patch.object(
                tools.models, "replicate_to_nodes", side_effect=self.replicate
            ),
        ):
            yield self


@contextmanager
def _fleet_services(fleet):
    """Every rank of a ``create_deployment`` reaches the fleet's own nodes, and
    readiness answers at once."""
    with (
        patch.object(docker_state, "rank_services", return_value=fleet.services),
        patch.object(docker_lifecycle, "_wait_ready", return_value=None),
    ):
        yield


def _settled(dep_id: str, statuses: tuple[str, ...], timeout: float = 5.0) -> dict:
    """The record once it has reached one of ``statuses``."""
    deadline = time.monotonic() + timeout
    record: dict = {}
    while time.monotonic() < deadline:
        record = nr.get_deployment(dep_id) or {}
        if record.get("status") in statuses:
            break
        time.sleep(0.02)
    for thread in threading.enumerate():
        if thread.name == f"native-deploy-{dep_id}":
            thread.join(timeout=timeout)
    return nr.get_deployment(dep_id) or record


def _events_of(dep_id: str) -> list[tuple[str, str]]:
    from spark_pulse.tools import event_log

    return [
        (str(e["type"]), str(e["message"]))
        for e in event_log.history(dep_id, limit=200)["events"]
    ]


class TestTheRunsFilesAreCopiedToItsNodesFirst:
    """A node of the run that lacks the model is sent it before any rank starts.

    It used to be a pre-flight warning and a manual ``POST …/sync``; a deploy
    made without it launched a worker with nothing to load.
    """

    def test_a_worker_without_the_model_is_copied_to_before_any_rank_starts(
        self, native, fleet
    ):
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})
        copies.hold = threading.Event()

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            dep_id = record["id"]
            try:
                # The POST is back while the copy runs, and the record says
                # what it is waiting for.
                assert record["status"] == "pulling"
                assert copies.began.wait(timeout=5), "the copy never began"
                waiting = nr.get_deployment(dep_id)
                assert waiting["status"] == "pulling"
                assert waiting["copying"] == [
                    {
                        "repo": "Qwen/Qwen3-8B",
                        "node": PAIR[1],
                        "bytes_expected": MODEL_BYTES,
                    }
                ]
                assert f"Qwen/Qwen3-8B to {PAIR[1]} is still being copied" in (
                    native.get_logs(dep_id)
                )
                assert fleet.verbs("run_container") == []
            finally:
                copies.hold.set()
            settled = _settled(dep_id, ("running", "error", "stopped"))

        assert settled["status"] == "running"
        assert not settled.get("copying")
        assert copies.copied == [("Qwen/Qwen3-8B", [PAIR[1]])]
        kinds = [kind for kind, _node, _name in fleet.journal]
        assert kinds.index("replicate") < kinds.index("run_container")
        assert len(fleet.verbs("run_container")) == 2

    def test_the_copy_is_announced_when_it_starts_and_when_it_lands(
        self, native, fleet
    ):
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR, wait=True)

        assert record["status"] == "running"
        events = dict(_events_of(record["id"]))
        assert events["model.replication.started"] == (
            f"copying Qwen/Qwen3-8B to {PAIR[1]} (16.0 GB)"
        )
        assert events["model.replication.verified"] == (
            f"copied Qwen/Qwen3-8B to {PAIR[1]} (16.0 GB)"
        )

    def test_a_repository_the_recipe_names_is_copied_too_each_once(self, native, fleet):
        copies = NodeCopies(
            fleet.journal,
            lacking={"Qwen/Qwen3-8B": {PAIR[1]}, EXTRA_REPO: {PAIR[0], PAIR[1]}},
        )

        with (
            patch.dict(RECIPES, {V1_TP2_WITH_EXTRA["id"]: V1_TP2_WITH_EXTRA}),
            _fleet_services(fleet),
            copies.installed(),
        ):
            CATALOGUE.append({"id": EXTRA_REPO, "source": "hf", "path": "/m/extra"})
            try:
                record = native.create_deployment(
                    "qwen3-8b-tp2-extra", nodes=PAIR, wait=True
                )
            finally:
                CATALOGUE.pop()

        assert record["status"] == "running"
        assert copies.copied == [
            ("Qwen/Qwen3-8B", [PAIR[1]]),
            (EXTRA_REPO, [PAIR[0], PAIR[1]]),
        ]

    def test_only_the_repository_a_node_lacks_is_copied(self, native, fleet):
        copies = NodeCopies(fleet.journal, lacking={EXTRA_REPO: {PAIR[1]}})

        with (
            patch.dict(RECIPES, {V1_TP2_WITH_EXTRA["id"]: V1_TP2_WITH_EXTRA}),
            _fleet_services(fleet),
            copies.installed(),
        ):
            CATALOGUE.append({"id": EXTRA_REPO, "source": "hf", "path": "/m/extra"})
            try:
                native.create_deployment("qwen3-8b-tp2-extra", nodes=PAIR, wait=True)
            finally:
                CATALOGUE.pop()

        assert copies.copied == [(EXTRA_REPO, [PAIR[1]])]

    def test_nodes_that_already_hold_everything_start_as_they_always_did(
        self, native, fleet
    ):
        copies = NodeCopies(fleet.journal)

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            dep_id = record["id"]
            settled = _settled(dep_id, ("running", "error", "stopped"))

        # Started inline: no "pulling" record, no deploy thread, no copy.
        assert record["status"] == "starting"
        assert settled["status"] == "running"
        assert copies.copied == []
        assert "copying" not in settled
        assert not record.get("warnings")
        assert [kind for kind, _n, _name in fleet.journal].count("replicate") == 0

    def test_a_node_slow_to_say_what_it_holds_does_not_hold_up_the_create(
        self, native, fleet
    ):
        create_returned = threading.Event()
        answered_after_it = []

        def _slow(_plan):
            # Bounded, so a create that does wait fails here and does not hang.
            answered_after_it.append(create_returned.wait(10))
            return [], []

        with (
            _fleet_services(fleet),
            patch.object(docker_lifecycle, "ASK_NODES_SECONDS", 0.05),
            patch.object(docker_replication, "needed", side_effect=_slow),
        ):
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            create_returned.set()
            settled = _settled(record["id"], ("running", "error", "stopped"))

        assert answered_after_it == [True]
        # The start moved to the background and took the answer there.
        assert record["status"] == "pulling"
        assert settled["status"] == "running"

    def test_a_run_on_the_control_node_alone_asks_nothing(self, native, docker):
        copies = NodeCopies([], lacking={"Qwen/Qwen3-8B": {""}})

        with _one_service(docker), copies.installed():
            with patch.object(docker_lifecycle, "_wait_ready", return_value=None):
                record = native.create_deployment("qwen3-8b")
                _settled(record["id"], ("running", "error", "stopped"))

        assert record["status"] == "starting"
        assert copies.asked == []
        assert copies.copied == []

    def test_a_repository_the_control_node_does_not_hold_is_not_asked_about(
        self, native, fleet
    ):
        """Present on the strength of the nodes' own copies: nothing to copy from."""
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)

        with (
            copies.installed(),
            patch.object(tools.models, "get_model", return_value=None),
        ):
            assert docker_replication.needed(plan) == ([], [])

        assert copies.asked == []

    def test_a_failed_copy_starts_no_rank_and_names_the_repository_and_node(
        self, native, fleet
    ):
        copies = NodeCopies(
            fleet.journal,
            lacking={"Qwen/Qwen3-8B": {PAIR[1]}},
            failing={("Qwen/Qwen3-8B", PAIR[1]): "DiskFull: no space left on device"},
        )

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            assert record["status"] == "pulling"
            settled = _settled(record["id"], ("running", "error", "stopped"))

        assert settled["status"] == "error"
        assert settled["error_message"].startswith(
            f"could not copy Qwen/Qwen3-8B to {PAIR[1]}: "
            "DiskFull: no space left on device"
        )
        assert fleet.verbs("run_container") == []
        assert not settled.get("copying")
        kinds = [kind for kind, _message in _events_of(record["id"])]
        assert "model.replication.failed" in kinds
        assert "deployment_error" in kinds

    def test_a_copy_that_cannot_start_fails_the_run_the_same_way(self, native, fleet):
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})

        with (
            _fleet_services(fleet),
            copies.installed(),
            patch.object(
                tools.models,
                "replicate_to_nodes",
                side_effect=ValueError("Local copy of Qwen/Qwen3-8B is partial"),
            ),
        ):
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR, wait=True)

        assert record["status"] == "error"
        assert record["error_message"].startswith(
            f"could not copy Qwen/Qwen3-8B to {PAIR[1]}: Local copy of"
        )
        assert fleet.verbs("run_container") == []

    def test_a_node_that_cannot_be_asked_does_not_hold_the_run_back(
        self, native, fleet
    ):
        copies = NodeCopies(fleet.journal, unasked={"Qwen/Qwen3-8B": {PAIR[1]}})

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            settled = _settled(record["id"], ("running", "error", "stopped"))

        assert record["status"] == "starting"
        assert settled["status"] == "running"
        assert copies.copied == []
        assert any(
            f"could not ask {PAIR[1]} whether Qwen/Qwen3-8B is there "
            "(agent is not connected)" in warning
            for warning in settled["warnings"]
        )

    def test_a_presence_that_raises_is_a_warning_not_a_refusal(self, native, fleet):
        with (
            _fleet_services(fleet),
            patch.object(
                tools.models, "presence", side_effect=RuntimeError("no registry")
            ),
            patch.object(tools.models, "replicate_to_nodes") as replicate,
        ):
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR, wait=True)

        assert record["status"] == "running"
        replicate.assert_not_called()
        assert any("no registry" in warning for warning in record["warnings"])

    def test_a_stop_during_the_copy_starts_no_rank(self, native, fleet):
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})
        copies.hold = threading.Event()

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            dep_id = record["id"]
            try:
                assert copies.began.wait(timeout=5), "the copy never began"
                assert docker_replication.is_active(dep_id)
                stopped = native.stop_deployment(dep_id, services=fleet.services)
                assert stopped["status"] == "stopped"
            finally:
                copies.hold.set()
            settled = _settled(dep_id, ("stopped", "running", "error"))

        assert settled["status"] == "stopped"
        assert settled.get("error_message") is None
        assert not settled.get("copying")
        assert fleet.verbs("run_container") == []
        assert not docker_replication.is_active(dep_id)

    def test_a_delete_during_the_copy_leaves_no_record_and_no_container(
        self, native, fleet
    ):
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})
        copies.hold = threading.Event()

        with _fleet_services(fleet), copies.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            dep_id = record["id"]
            try:
                assert copies.began.wait(timeout=5), "the copy never began"
                assert native.delete_deployment(dep_id, services=fleet.services)
            finally:
                copies.hold.set()
            _settled(dep_id, ("stopped", "running", "error"), timeout=1.0)

        assert nr.get_deployment(dep_id) is None
        assert fleet.verbs("run_container") == []

    def test_a_missing_image_and_a_missing_model_are_both_fetched_on_one_thread(
        self, native, fleet
    ):
        """The image first, then the files, then the ranks."""
        copies = NodeCopies(fleet.journal, lacking={"Qwen/Qwen3-8B": {PAIR[1]}})
        image_ref = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False).container.image
        _forget_image(fleet.nodes[PAIR[1]], image_ref)
        worker = fleet.nodes[PAIR[1]]

        def _pull(ref, progress=None, cancel=None, **_kwargs):
            fleet.journal.append(("pull_image", PAIR[1], ref))
            worker.client.images.add(ref)
            return {"image_ref": ref, "percent": 100.0}

        with (
            _fleet_services(fleet),
            copies.installed(),
            patch.object(worker, "pull_image", side_effect=_pull),
            patch.object(docker_images, "_registry_copy", return_value=""),
        ):
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            assert record["status"] == "pulling"
            settled = _settled(record["id"], ("running", "error", "stopped"))

        assert settled["status"] == "running", settled.get("error_message")
        kinds = [kind for kind, _node, _name in fleet.journal]
        assert (
            kinds.index("pull_image")
            < kinds.index("replicate")
            < kinds.index("run_container")
        )

    def test_an_rpc_worker_loads_nothing_so_nothing_is_copied_to_it(self, native):
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)
        assert docker_replication.loading_peers(plan) == PAIR

        plan.rpc_port = 50052
        assert docker_replication.loading_peers(plan) == [PAIR[0]]

    def test_the_control_node_is_never_a_destination(self, native):
        control = next(
            n.address for n in tools.node_registry.list_nodes() if n.is_control_plane
        )
        plan = native.plan("qwen3-8b-tp2", nodes=PAIR, solo=False)
        plan.rank_plans[0].node = control

        assert docker_replication.loading_peers(plan) == [PAIR[1]]


# ── The model is narrowed once the run is ready ──────────────────────────────


@pytest.fixture
def narrowing_allowed(monkeypatch):
    """``models.narrow_after_start`` is off by default; these runs turn it on."""
    monkeypatch.setattr(
        type(config), "models_narrow_after_start", property(lambda _s: True)
    )


docker_narrowing = importlib.import_module(
    "spark_pulse.tools.backends.docker.narrowing"
)

KEEP = ["*.json", "model-00043-of-00043.safetensors"]
V2_KEEPS = {**V2_RECIPE, "id": "pack-keeps", "keep_after_start": list(KEEP)}
V2_KEEPS_PAIR = {
    **V2_KEEPS,
    "id": "pack-keeps-pair",
    "defaults": {"port": 30000, "tensor_parallel": 2},
}
V2_KEEPS_WITH_EXTRA = {
    **V2_KEEPS_PAIR,
    "id": "pack-keeps-extra",
    "downloads": [{"repo": EXTRA_REPO, "patterns": []}],
}
KEEPING = (V2_KEEPS, V2_KEEPS_PAIR, V2_KEEPS_WITH_EXTRA)


def _fleet_or_first(fleet):
    """The fleet's node for an address, and its first node for a solo run."""
    return lambda address: fleet.nodes.get(address) or fleet.nodes[NODES[0]]


@contextmanager
def _ready_at_once(fleet):
    """As ``_fleet_services``, for runs that name no node as well."""
    with (
        patch.object(
            docker_state, "rank_services", return_value=_fleet_or_first(fleet)
        ),
        patch.object(docker_lifecycle, "_wait_ready", return_value=None),
    ):
        yield


class Narrowing:
    """Stands where ``tools.models.narrow_model`` deletes: what it was asked,
    and an answer of the caller's choosing."""

    def __init__(self, rows=None, error: Exception | None = None):
        self.calls: list[dict] = []
        self.rows = rows
        self.error = error
        self.stop_reasons: list = []

    def __call__(self, model, patterns, nodes=None, proceed=None, notify=None, **_kw):
        self.calls.append(
            {"model": model, "patterns": list(patterns), "nodes": list(nodes or [])}
        )
        if self.error is not None:
            raise self.error
        if proceed is not None:
            self.stop_reasons.append(proceed())
        rows = self.rows
        if rows is None:
            rows = [
                {"node": node, "state": "narrowed", "freed_bytes": 5 * 10**9}
                for node in ["", *(nodes or [])]
            ]
        for row in rows:
            if row["state"] == "narrowed" and notify is not None:
                notify("started", {**row, "bytes_expected": row["freed_bytes"]})
                notify("finished", dict(row))
        return {"model": model, "copies": rows, "freed_bytes": 0}

    @contextmanager
    def installed(self):
        with (
            patch.dict(RECIPES, {r["id"]: r for r in KEEPING}),
            patch.object(tools.models, "narrow_model", side_effect=self),
        ):
            yield self


def _watched(dep_id: str, timeout: float = 5.0) -> dict:
    """The record once the run's watcher and any narrowing it began are done."""
    record = _settled(dep_id, ("running", "error", "stopped"), timeout)
    for thread in threading.enumerate():
        if thread.name in (f"native-ready-{dep_id}", f"native-deploy-{dep_id}"):
            thread.join(timeout=timeout)
    assert docker_narrowing.wait(dep_id, timeout), "the narrowing never ended"
    return nr.get_deployment(dep_id) or record


class TestTheModelIsNarrowedOnceTheRunIsReady:
    """A recipe's ``keep_after_start`` deletes the rest of its model, and only
    after a run of it has answered."""

    @pytest.fixture(autouse=True)
    def _allowed(self, narrowing_allowed):
        pass

    def test_the_plan_carries_what_the_recipe_keeps(self, native):
        with Narrowing().installed():
            assert native.plan("pack-keeps").keep_after_start == KEEP
        assert native.plan("generic").keep_after_start == []

    def test_a_run_asked_to_serve_another_model_keeps_all_of_it(self, native):
        """The patterns name files of the recipe's own model."""
        with Narrowing().installed():
            plan = native.plan("pack-keeps", model=IMAGE_MODEL)

        assert plan.model == IMAGE_MODEL
        assert plan.keep_after_start == []

    def test_nothing_happens_for_a_recipe_without_the_key(self, native, fleet):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("qwen3-8b-tp2", nodes=PAIR)
            settled = _watched(record["id"])

        assert settled["status"] == "running"
        assert narrowing.calls == []
        assert not [k for k, _m in _events_of(record["id"]) if "narrow" in k]

    def test_the_model_is_narrowed_after_the_watcher_sees_the_run_ready(
        self, native, fleet
    ):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            settled = _watched(record["id"])
            peers = docker_replication.loading_peers(
                native.plan("pack-keeps-pair", nodes=PAIR, solo=False)
            )

        assert settled["status"] == "running"
        assert settled["ready_at"]
        assert narrowing.calls == [
            {"model": "Qwen/Qwen3-8B", "patterns": KEEP, "nodes": peers}
        ]
        assert peers, "a pair has a node that is not the control node"

    def test_the_waiting_start_narrows_it_too(self, native, fleet):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR, wait=True)
            assert docker_narrowing.wait(record["id"], 5)

        assert record["status"] == "running"
        assert len(narrowing.calls) == 1

    def test_each_copy_is_announced_when_it_starts_and_when_it_ends(
        self, native, fleet
    ):
        narrowing = Narrowing(
            rows=[{"node": "", "state": "narrowed", "freed_bytes": 190 * 10**9}]
        )

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(record["id"], 5)

        events = dict(_events_of(record["id"]))
        assert events["model.narrow.started"] == (
            "narrowing Qwen/Qwen3-8B on the control node to "
            "*.json, model-00043-of-00043.safetensors"
        )
        assert events["model.narrow.completed"] == (
            "narrowed Qwen/Qwen3-8B on the control node: 190.0 GB freed"
        )
        assert "model.narrow.skipped" not in events

    def test_nothing_happens_before_the_run_is_ready(self, native, fleet):
        """Launched is not ready: the watcher has not seen an answer yet."""
        narrowing = Narrowing()
        release = threading.Event()

        def _never_yet(*_args, **_kwargs):
            assert release.wait(timeout=5)

        with (
            patch.object(
                docker_state, "rank_services", return_value=_fleet_or_first(fleet)
            ),
            patch.object(docker_lifecycle, "_wait_ready", side_effect=_never_yet),
            narrowing.installed(),
        ):
            record = native.create_deployment("pack-keeps")
            try:
                assert record["status"] == "starting"
                time.sleep(0.1)
                assert narrowing.calls == []
            finally:
                release.set()
            _watched(record["id"])

        assert len(narrowing.calls) == 1

    def test_a_run_that_never_becomes_ready_deletes_nothing(self, native, fleet):
        narrowing = Narrowing()

        with (
            patch.object(
                docker_state, "rank_services", return_value=_fleet_or_first(fleet)
            ),
            patch.object(
                docker_lifecycle,
                "_wait_ready",
                side_effect=nr.NativeRuntimeError("the engine exited"),
            ),
            narrowing.installed(),
        ):
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            settled = _watched(record["id"])
            waited = native.create_deployment("pack-keeps-pair", nodes=PAIR, wait=True)
            assert docker_narrowing.wait(waited["id"], 5)

        assert settled["status"] == "error"
        assert waited["status"] == "error"
        assert narrowing.calls == []

    def test_a_run_stopped_while_it_was_starting_deletes_nothing(self, native, fleet):
        narrowing = Narrowing()
        release = threading.Event()

        def _held(*_args, **_kwargs):
            assert release.wait(timeout=5)

        with (
            patch.object(
                docker_state, "rank_services", return_value=_fleet_or_first(fleet)
            ),
            patch.object(docker_lifecycle, "_wait_ready", side_effect=_held),
            narrowing.installed(),
        ):
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            native.stop_deployment(record["id"])
            release.set()
            settled = _watched(record["id"])

        assert settled["status"] == "stopped"
        assert narrowing.calls == []

    def test_a_hook_called_for_a_run_that_is_not_ready_does_nothing(
        self, native, fleet
    ):
        """The last line of defence, whoever calls it."""
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            plan = native.plan("pack-keeps")
            native.persist_planned_record(plan, "starting")
            assert docker_narrowing.run(plan) is None

        assert narrowing.calls == []

    def test_a_repository_the_recipes_downloads_names_is_never_narrowed(
        self, native, fleet
    ):
        narrowing = Narrowing()
        copies = NodeCopies(fleet.journal)

        with _ready_at_once(fleet), copies.installed(), narrowing.installed():
            CATALOGUE.append({"id": EXTRA_REPO, "source": "hf", "path": "/m/extra"})
            try:
                record = native.create_deployment("pack-keeps-extra", nodes=PAIR)
                _watched(record["id"])
            finally:
                CATALOGUE.pop()

        assert [call["model"] for call in narrowing.calls] == ["Qwen/Qwen3-8B"]

    def test_a_run_that_reads_the_model_as_another_repository_defers_it(self):
        """Its ``downloads``, or a draft its recipe names: still a reader."""
        records = [
            {
                "id": "extra",
                "status": "running",
                "model": "acme/other",
                "downloads": [{"repo": "Qwen/Qwen3-8B", "patterns": []}],
            },
            {
                "id": "intent",
                "status": "starting",
                "model": "acme/other",
                "intent": {
                    "recipe": {
                        "model": "acme/other",
                        "downloads": [{"repo": "Qwen/Qwen3-8B"}],
                    }
                },
            },
            {"id": "unrelated", "status": "running", "model": "acme/other"},
        ]
        with patch.object(tools.deployment_records, "load", return_value=records):
            users = docker_narrowing.others_using("Qwen/Qwen3-8B", "me")

        assert users == ["extra", "intent"]

    def test_a_lost_lease_while_reporting_a_failure_does_not_kill_the_thread(self):
        from spark_pulse.tools import leadership

        plan = SimpleNamespace(deployment_id="d1", model="Qwen/Qwen3-8B")
        with (
            patch.object(docker_narrowing, "run", side_effect=RuntimeError("boom")),
            patch.object(
                docker_narrowing,
                "_warn",
                side_effect=leadership.NotLeader("the lease moved"),
            ),
        ):
            docker_narrowing._guarded(plan)  # returns; nothing escapes

    def test_another_run_of_the_same_model_defers_it(self, native, fleet):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            other = native.create_deployment("qwen3-8b", wait=True)
            assert other["status"] == "running"
            record = native.create_deployment("pack-keeps", nodes=PAIR[1:])
            settled = _watched(record["id"])

        assert narrowing.calls == []
        assert settled["status"] == "running"
        events = dict(_events_of(record["id"]))
        assert other["id"] in events["model.narrow.skipped"]
        assert any(other["id"] in w for w in settled["warnings"])

    def test_a_finished_run_of_the_same_model_does_not_defer_it(self, native, fleet):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            other = native.create_deployment("qwen3-8b", wait=True)
            native.stop_deployment(other["id"])
            record = native.create_deployment("pack-keeps", nodes=PAIR[1:])
            _watched(record["id"])

        assert len(narrowing.calls) == 1

    def test_a_run_of_another_model_does_not_defer_it(self, native, fleet):
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            other = native.create_deployment("flux2-klein-image", wait=True)
            assert other["status"] == "running"
            record = native.create_deployment("pack-keeps", nodes=PAIR[1:])
            _watched(record["id"])

        assert len(narrowing.calls) == 1

    def test_the_question_is_asked_again_before_each_copy_is_touched(
        self, native, fleet
    ):
        """A run of the model that began meanwhile stops the next deletion."""
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(record["id"], 5)
            assert narrowing.stop_reasons == [None]
            native.create_deployment("qwen3-8b", nodes=PAIR[1:], wait=True)
            reason = docker_narrowing._stop_reason("Qwen/Qwen3-8B", record["id"])

        assert "uses Qwen/Qwen3-8B too" in reason

    def test_a_run_that_does_not_say_which_model_it_uses_defers_it(self, native, fleet):
        """An adopted container: what it reads is unknown, not another model."""
        narrowing = Narrowing()

        with _ready_at_once(fleet), narrowing.installed():
            adopted = native.plan("flux2-klein-image")
            native.persist_planned_record(adopted, "starting")
            docker_state._update_record(
                adopted.deployment_id,
                status="running",
                ready_at=docker_state._now(),
                model="",
                intent=None,
                params={},
            )
            record = native.create_deployment("pack-keeps", nodes=PAIR[1:])
            settled = _watched(record["id"])

        assert narrowing.calls == []
        assert any(adopted.deployment_id in w for w in settled["warnings"])

    def test_a_control_plane_that_is_not_the_leader_does_nothing(self, native, fleet):
        from spark_pulse.tools import leadership

        narrowing = Narrowing()

        with (
            _ready_at_once(fleet),
            narrowing.installed(),
            patch.object(leadership, "is_leader", return_value=False),
        ):
            plan = native.plan("pack-keeps")
            native.persist_planned_record(plan, "starting")
            docker_state._update_record(
                plan.deployment_id, status="running", ready_at=docker_state._now()
            )
            assert docker_narrowing.run(plan) is None

        assert narrowing.calls == []
        assert not [k for k, _m in _events_of(plan.deployment_id) if "narrow" in k]

    def test_a_failure_while_narrowing_leaves_the_run_running_with_a_warning(
        self, native, fleet
    ):
        narrowing = Narrowing(error=OSError("the disk went read-only"))

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            settled = _watched(record["id"])

        assert settled["status"] == "running"
        assert settled["ready_at"]
        assert not settled.get("error_message")
        events = dict(_events_of(record["id"]))
        assert "the disk went read-only" in events["model.narrow.skipped"]
        assert "deployment_error" not in events
        assert any("the disk went read-only" in w for w in settled["warnings"])

    def test_a_copy_that_was_refused_is_a_warning_naming_the_node_and_why(
        self, native, fleet
    ):
        narrowing = Narrowing(
            rows=[
                {"node": "", "state": "narrowed", "freed_bytes": 10**9},
                {
                    "node": PAIR[1],
                    "state": "skipped",
                    "reason": "its copy is partial (2 file(s) missing)",
                    "freed_bytes": 0,
                },
            ]
        )

        with _ready_at_once(fleet), narrowing.installed():
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            settled = _watched(record["id"])

        assert settled["status"] == "running"
        events = dict(_events_of(record["id"]))
        assert events["model.narrow.skipped"] == (
            f"narrowing Qwen/Qwen3-8B on {PAIR[1]} skipped: "
            "its copy is partial (2 file(s) missing)"
        )
        assert "model.narrow.completed" in events

    def test_with_the_setting_off_nothing_is_narrowed_and_the_run_is_told_nothing(
        self, native, fleet
    ):
        """The operator's own choice is not a warning on every run."""
        narrowing = Narrowing()

        with (
            _ready_at_once(fleet),
            narrowing.installed(),
            patch.object(
                type(config), "models_narrow_after_start", property(lambda _s: False)
            ),
        ):
            record = native.create_deployment("pack-keeps-pair", nodes=PAIR)
            settled = _watched(record["id"])
            plan = native.plan("pack-keeps")

        assert settled["status"] == "running"
        assert narrowing.calls == []
        assert not [k for k, _m in _events_of(record["id"]) if "narrow" in k]
        assert not [w for w in settled["warnings"] if "keep_after_start" in w]
        # The plan still shows what the recipe asks for.
        assert plan.keep_after_start == KEEP
        assert not [w for w in plan.warnings if "keep_after_start" in w]

    def test_turning_the_setting_off_meanwhile_stops_the_next_copy(self, native):
        with patch.object(
            type(config), "models_narrow_after_start", property(lambda _s: False)
        ):
            reason = docker_narrowing._stop_reason("Qwen/Qwen3-8B", "any")

        assert "narrow_after_start" in reason

    def test_the_plan_warns_of_the_deletion_while_a_copy_is_not_narrowed_yet(
        self, native
    ):
        pending = {"pending": True, "bytes": 190 * 10**9}

        with (
            Narrowing().installed(),
            patch.object(tools.models, "narrow_pending", return_value=pending) as asked,
        ):
            plan = native.plan("pack-keeps")

        asked.assert_called_once_with("Qwen/Qwen3-8B", KEEP)
        said = [w for w in plan.warnings if "keep_after_start" in w]
        assert said == [
            "once this run is ready, every file of Qwen/Qwen3-8B that matches "
            "none of *.json, model-00043-of-00043.safetensors is deleted from "
            "the run's nodes and the control node, about 190.0 GB on each (the "
            "recipe's keep_after_start); the model has to be downloaded again "
            "to get them back"
        ]

    def test_the_plan_says_no_figure_when_the_size_is_not_known(self, native):
        with (
            Narrowing().installed(),
            patch.object(
                tools.models,
                "narrow_pending",
                return_value={"pending": True, "bytes": None},
            ),
        ):
            plan = native.plan("pack-keeps")

        said = [w for w in plan.warnings if "keep_after_start" in w]
        assert len(said) == 1 and "about" not in said[0]

    def test_the_plan_does_not_warn_once_the_copy_is_narrowed(self, native):
        with (
            Narrowing().installed(),
            patch.object(
                tools.models,
                "narrow_pending",
                return_value={"pending": False, "bytes": 0},
            ),
        ):
            plan = native.plan("pack-keeps")

        assert plan.keep_after_start == KEEP
        assert not [w for w in plan.warnings if "keep_after_start" in w]

    def test_a_plan_of_a_recipe_without_the_key_asks_and_says_nothing(self, native):
        with patch.object(tools.models, "narrow_pending") as asked:
            plan = native.plan("qwen3-8b")

        asked.assert_not_called()
        assert not [w for w in plan.warnings if "keep_after_start" in w]

    def test_a_warning_that_cannot_be_worked_out_never_fails_the_plan(self, native):
        with (
            Narrowing().installed(),
            patch.object(
                tools.models, "narrow_pending", side_effect=OSError("unreadable")
            ),
        ):
            plan = native.plan("pack-keeps")

        assert len([w for w in plan.warnings if "keep_after_start" in w]) == 1

    def test_narrowing_and_the_copy_stage_never_run_on_one_repository_at_once(
        self, native, fleet
    ):
        """It holds the copy stage's own lock on the repository."""
        held: list[bool] = []

        def _narrow(model, patterns, **_kwargs):
            held.append(docker_replication._repo_lock(model).locked())
            return {"model": model, "copies": []}

        with (
            _ready_at_once(fleet),
            patch.dict(RECIPES, {V2_KEEPS["id"]: V2_KEEPS}),
            patch.object(tools.models, "narrow_model", side_effect=_narrow),
        ):
            record = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(record["id"], 5)

        assert held == [True]
        assert not docker_replication._repo_lock("Qwen/Qwen3-8B").locked()


class TestNarrowingInSimulation:
    """The whole path with nothing patched but the engine's answer: simulation's
    own ``narrow_model`` stands for the deletions."""

    @pytest.fixture(autouse=True)
    def _allowed(self, narrowing_allowed):
        pass

    @pytest.fixture(autouse=True)
    def _fresh(self):
        tools.models._narrowed.clear()
        yield
        tools.models._narrowed.clear()

    def test_a_run_of_another_recipe_is_refused_on_a_copy_cut_down_for_this_one(
        self, native, fleet
    ):
        """It would start on files that are gone: the plan says so, and the
        start fails naming the way back, instead of the engine failing at load."""
        with (
            _ready_at_once(fleet),
            patch.dict(RECIPES, {V2_KEEPS["id"]: V2_KEEPS, "generic": V2_RECIPE}),
            patch.object(tools.models, "_revision_of", return_value="rev1"),
        ):
            first = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(first["id"], 5)
            native.stop_deployment(first["id"])
            plan = native.plan("generic")
            other = native.create_deployment("generic", wait=True)
            again = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(again["id"], 5)

        assert any("cut down" in w for w in plan.warnings)
        assert other["status"] == "error"
        assert "cut down to *.json" in other["error_message"]
        assert "Download the model again" in other["error_message"]
        # The recipe the copy was cut down for still starts on it.
        assert again["status"] == "running"

    @pytest.mark.usefixtures("runs_take_no_memory")
    def test_a_second_run_of_the_recipe_that_cut_it_down_warns_of_nothing(
        self, native, fleet
    ):
        """The first is still running, so narrowing defers; but there is
        nothing left to narrow, and a warning would never clear."""
        with (
            _ready_at_once(fleet),
            patch.dict(RECIPES, {V2_KEEPS["id"]: V2_KEEPS}),
            patch.object(tools.models, "_revision_of", return_value="rev1"),
        ):
            first = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(first["id"], 5)
            second = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(second["id"], 5)
            settled = nr.get_deployment(second["id"])

        assert second["status"] == "running"
        kinds = [kind for kind, _message in _events_of(second["id"])]
        assert "model.narrow.skipped" not in kinds
        assert not [w for w in settled.get("warnings") or [] if "not narrowed" in w]

    def test_a_wait_for_a_narrowing_keeps_the_run_alive_and_yields_to_a_stop(self):
        plan = SimpleNamespace(
            deployment_id="waiting", model="Qwen/Qwen3-8B", keep_after_start=[]
        )
        lock = docker_replication._repo_lock("Qwen/Qwen3-8B")
        stamps: list[str] = []
        polls = iter([False, False, True])
        lock.acquire()
        try:
            with (
                patch.object(docker_replication, "LOCK_POLL_SECONDS", 0.01),
                patch.object(docker_state, "touch_progress", side_effect=stamps.append),
            ):
                answer = docker_narrowing.settle(plan, lambda: next(polls))
        finally:
            lock.release()

        assert answer is None
        assert stamps == ["waiting"] * 3, "each poll says the run is alive"

    def test_a_run_started_while_its_model_is_narrowed_waits_for_it(
        self, native, fleet
    ):
        lock = docker_replication._repo_lock("Qwen/Qwen3-8B")
        with (
            _ready_at_once(fleet),
            patch.dict(RECIPES, {"generic": V2_RECIPE}),
        ):
            lock.acquire()
            try:
                record = native.create_deployment("generic")
                time.sleep(0.3)
                held = nr.get_deployment(record["id"])["status"]
            finally:
                lock.release()
            settled = _watched(record["id"])

        assert record["status"] == "pulling"
        assert held == "pulling", "it started while the files were being deleted"
        assert settled["status"] == "running"

    def test_the_first_ready_run_narrows_and_the_second_finds_nothing_to_do(
        self, native, fleet
    ):
        with (
            _ready_at_once(fleet),
            patch.dict(RECIPES, {V2_KEEPS["id"]: V2_KEEPS}),
            patch.object(tools.models, "_revision_of", return_value="rev1"),
            patch.dict(CATALOGUE[0], {"size_bytes": 200 * 10**9}),
        ):
            first = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(first["id"], 5)
            native.stop_deployment(first["id"])
            second = native.create_deployment("pack-keeps", wait=True)
            assert docker_narrowing.wait(second["id"], 5)

        assert first["status"] == "running"
        assert second["status"] == "running"
        kinds = [kind for kind, _message in _events_of(first["id"])]
        assert kinds.count("model.narrow.started") == 1
        assert kinds.count("model.narrow.completed") == 1
        again = [kind for kind, _message in _events_of(second["id"])]
        assert not [kind for kind in again if "narrow" in kind]
        # And the second start had nothing to copy: it never went to pulling.
        assert "model.replication.started" not in again
        assert [w for w in first["warnings"] if "keep_after_start" in w]
        assert not [w for w in second["warnings"] if "keep_after_start" in w]


class TestARunWhoseWatcherDied:
    """A run that launched and was never seen ready is judged again.

    The readiness wait is a thread of the process that launched the run. A
    restart, or a lease that moved while the engine loaded, ended it, and the
    record then said ``starting`` for ever with nobody asking again.
    """

    @staticmethod
    def _wait_until(predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def _launched_and_orphaned(self, native, docker):
        plan = native.plan("qwen3-8b")
        record = native.start(plan, docker=docker, wait=False)
        assert record["status"] == "starting" and record["started_at"]
        # Nobody was given the claim, so none is left: this is the run whose
        # watcher died with its process.
        assert plan.deployment_id not in docker_lifecycle._watching
        return plan

    def test_recovery_resumes_the_wait_and_the_run_becomes_ready(self, native, docker):
        plan = self._launched_and_orphaned(native, docker)

        with (
            _one_service(docker),
            patch.object(docker_lifecycle, "probe_ready", return_value=True),
        ):
            native.list_deployments()
            assert self._wait_until(
                lambda: native.get_deployment(plan.deployment_id)["status"] == "running"
            )

        record = native.get_deployment(plan.deployment_id)
        assert record["ready_at"]
        kinds = [kind for kind, _ in _events_of(plan.deployment_id)]
        assert kinds.count("deployment_ready") == 1

    def test_a_resumed_wait_that_finds_the_engine_dead_fails_the_run(
        self, native, docker
    ):
        plan = self._launched_and_orphaned(native, docker)
        container = docker.client.containers.get(plan.container.name)
        container.serve_process_running = False

        with (
            _one_service(docker),
            patch.object(docker_lifecycle, "probe_ready", return_value=False),
        ):
            native.list_deployments()
            assert self._wait_until(
                lambda: native.get_deployment(plan.deployment_id)["status"] == "error"
            )

        record = native.get_deployment(plan.deployment_id)
        assert record["error_message"]
        assert plan.container.name not in [
            c.name for c in docker.client.containers.list(all=True)
        ]

    def test_a_run_a_thread_here_is_waiting_on_is_not_waited_on_twice(
        self, native, docker
    ):
        plan = self._launched_and_orphaned(native, docker)

        with docker_lifecycle._watching_run(plan.deployment_id) as mine:
            assert mine
            started = docker_lifecycle.resume_watchers(
                tools.deployment_records.load(), services=lambda _n: docker
            )
        assert started == 0

    def test_a_run_being_stopped_is_not_resumed(self, native, docker):
        plan = self._launched_and_orphaned(native, docker)
        tools.reconciler.mark(
            plan.deployment_id, "in_progress", "stop requested", "stop"
        )
        assert (
            docker_lifecycle.resume_watchers(
                tools.deployment_records.load(), services=lambda _n: docker
            )
            == 0
        )

    def test_only_the_leader_resumes(self, native, docker):
        from spark_pulse.tools import leadership

        self._launched_and_orphaned(native, docker)
        with patch.object(leadership, "is_leader", return_value=False):
            assert (
                docker_lifecycle.resume_watchers(
                    tools.deployment_records.load(), services=lambda _n: docker
                )
                == 0
            )


class TestTheLauncherKeepsItsOwnWait:
    """A recovery pass cannot take the wait from the thread that launched."""

    def test_a_run_is_claimed_before_it_looks_abandoned(self, native, docker):
        plan = native.plan("qwen3-8b")
        handover = docker_lifecycle.WatchHandover()
        record = native.start(plan, docker=docker, wait=False, handover=handover)
        assert record["started_at"] and handover.claim is not None

        # The UI polls the list right after the POST: the record is launched
        # and its own watcher has not started yet.
        assert (
            docker_lifecycle.resume_watchers(
                tools.deployment_records.load(), services=lambda _n: docker
            )
            == 0
        )

        # The watcher then takes over the claim it was handed, and ends it.
        with patch.object(docker_lifecycle, "probe_ready", return_value=True):
            docker_lifecycle._watch_ready(
                lambda _n: docker, plan, 5, claim=handover.claim
            )
        assert plan.deployment_id not in docker_lifecycle._watching
        assert native.get_deployment(plan.deployment_id)["status"] == "running"

    def test_a_start_that_waits_ends_its_claim(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        assert plan.deployment_id not in docker_lifecycle._watching

    def test_the_launcher_narrows_once_and_a_resume_cannot_run_beside_it(
        self, native, docker
    ):
        plan = native.plan("qwen3-8b")
        plan.keep_after_start = ["*.json"]
        handover = docker_lifecycle.WatchHandover()
        native.start(plan, docker=docker, wait=False, handover=handover)
        narrowed: list[object] = []
        with (
            patch.object(docker_lifecycle, "probe_ready", return_value=True),
            patch.object(
                docker_lifecycle.narrowing,
                "after_ready",
                side_effect=lambda p: narrowed.append(p),
            ),
        ):
            assert (
                docker_lifecycle.resume_watchers(
                    tools.deployment_records.load(), services=lambda _n: docker
                )
                == 0
            )
            docker_lifecycle._watch_ready(
                lambda _n: docker, plan, 5, claim=handover.claim
            )
        assert len(narrowed) == 1

    def test_a_direct_start_that_ended_spawns_no_watcher_and_keeps_no_claim(
        self, native, docker
    ):
        spawned: list[str] = []

        def _start(plan, *, handover=None, **_kw):
            handover.claim = docker_lifecycle._claim_watch(plan.deployment_id)
            return {"status": "stopped"}

        with (
            patch.object(docker_lifecycle, "start", _start),
            patch.object(docker_lifecycle.images, "_image_missing", return_value=False),
            patch.object(
                docker_lifecycle, "_watch_ready", lambda *a, **k: spawned.append("w")
            ),
        ):
            docker_lifecycle.create_deployment("qwen3-8b")
        assert spawned == []
        assert not docker_lifecycle._watching

    def test_a_list_with_nothing_to_resume_reads_the_records_once(self, native, docker):
        calls: list[int] = []
        with patch.object(
            docker_lifecycle, "resume_watchers", lambda *a, **k: calls.append(1)
        ):
            native.list_deployments()
        assert calls == []

    def test_a_start_nobody_will_wait_on_leaves_no_claim(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=False)
        assert plan.deployment_id not in docker_lifecycle._watching

    def test_a_claim_that_is_not_handed_on_is_released(self):
        handover = docker_lifecycle.WatchHandover()
        handover.claim = docker_lifecycle._claim_watch("run-x")
        assert "run-x" in docker_lifecycle._watching

        handover.release()
        handover.release()

        assert "run-x" not in docker_lifecycle._watching

    def test_a_stopped_pulling_run_does_not_keep_the_claim(self, native, docker):
        """The background start returns early when the run was stopped, and
        the claim `start` made must not outlive it."""
        made: list[str] = []

        def _start(plan, *, handover=None, **_kw):
            handover.claim = docker_lifecycle._claim_watch(plan.deployment_id)
            made.append(plan.deployment_id)
            return {"status": "stopped"}

        with (
            patch.object(docker_lifecycle, "start", _start),
            patch.object(docker_lifecycle.images, "_image_missing", return_value=True),
        ):
            record = docker_lifecycle.create_deployment("qwen3-8b")
            deadline = time.monotonic() + 5
            while not made and time.monotonic() < deadline:
                time.sleep(0.02)
            assert made == [record["id"]]
            assert self._until_gone(record["id"])

    @staticmethod
    def _until_gone(dep_id: str) -> bool:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if dep_id not in docker_lifecycle._watching:
                return True
            time.sleep(0.02)
        return False

    def test_a_caller_without_the_claim_cannot_take_it_over(self, native, docker):
        plan = native.plan("qwen3-8b")
        mine = docker_lifecycle._claim_watch(plan.deployment_id)
        try:
            with docker_lifecycle._watching_run(plan.deployment_id, object()) as owner:
                assert owner is False
            # The one who holds it still does, and ends it when it is done.
            assert docker_lifecycle._watching[plan.deployment_id] is mine
        finally:
            docker_lifecycle._release_watch(plan.deployment_id, mine)
        assert plan.deployment_id not in docker_lifecycle._watching


class TestAResumedWaitKnowsWhatItWasStartedWith:
    """What the plan held and the record did not, kept on the record."""

    def _record(self, native, docker, **resume):
        plan = native.plan("qwen3-8b")
        plan.keep_after_start = ["*.json"]
        native.start(plan, docker=docker, wait=False)
        record = tools.deployment_records.get(plan.deployment_id)
        return plan, record

    def test_the_start_keeps_the_artifact_narrowing_and_timeout(self, native, docker):
        plan = native.plan("qwen3-8b")
        plan.keep_after_start = ["*.json"]
        native.start(plan, docker=docker, wait=False)
        record = tools.deployment_records.get(plan.deployment_id)

        assert record["resume"] == {
            "artifact": None,
            "keep_after_start": ["*.json"],
            "ready_timeout": config.deploy_ready_timeout_seconds,
        }
        # A start given its own deadline keeps that one, and a Mac's artifact.
        plan.artifact = {"kind": "download", "url": "u", "sha256": "s"}
        kept = docker_lifecycle._resume_data(plan, 321)
        assert kept["ready_timeout"] == 321
        assert kept["artifact"] == plan.artifact

    @staticmethod
    def _created(_node):
        class _Docker:
            def get_container_status(self, _name):
                return {"status": "created", "running": False}

        return _Docker()

    def test_a_mac_rank_that_is_created_is_not_an_exit_when_resumed(
        self, native, docker
    ):
        plan, record = self._record(native, docker)
        record["resume"] = {
            "artifact": {"kind": "system", "entry": "x"},
            "keep_after_start": [],
            "ready_timeout": 5,
        }
        resumed, _entries = docker_lifecycle._resumed_plan(record)
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            with pytest.raises(docker_lifecycle.NativeRuntimeError) as err:
                docker_lifecycle._wait_ready(self._created, resumed, 0.2, 0.05)
        assert "did not become ready" in str(err.value)

    def test_without_the_record_of_it_created_is_still_not_evidence(
        self, native, docker
    ):
        plan, record = self._record(native, docker)
        record.pop("resume", None)
        resumed, _entries = docker_lifecycle._resumed_plan(record)
        assert resumed.artifact is None and resumed.artifact_unknown
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            with pytest.raises(docker_lifecycle.NativeRuntimeError) as err:
                docker_lifecycle._wait_ready(self._created, resumed, 0.2, 0.05)
        assert "did not become ready" in str(err.value)

    def test_a_container_that_is_created_and_not_a_mac_job_is_an_exit(
        self, native, docker
    ):
        plan, record = self._record(native, docker)
        resumed, _entries = docker_lifecycle._resumed_plan(record)
        assert resumed.artifact is None
        with patch.object(docker_lifecycle, "probe_ready", return_value=False):
            with pytest.raises(docker_lifecycle.NativeRuntimeError) as err:
                docker_lifecycle._wait_ready(self._created, resumed, 5, 0.05)
        assert "did not become ready" not in str(err.value)

    def test_a_resumed_wait_narrows_with_what_the_run_started_with(
        self, native, docker
    ):
        plan, record = self._record(native, docker)
        resumed, _entries = docker_lifecycle._resumed_plan(record)
        assert resumed.keep_after_start == ["*.json"]
        assert resumed.model == record["model"]
        assert docker_lifecycle.narrowing.patterns_of(resumed) == ["*.json"]

    def test_the_wait_is_counted_from_the_resume_not_from_the_start(
        self, native, docker
    ):
        from datetime import datetime, timedelta, timezone

        plan, record = self._record(native, docker)
        old = (datetime.now(timezone.utc) - timedelta(minutes=14)).isoformat()
        tools.deployment_records.update(plan.deployment_id, started_at=old)
        given: list[float] = []

        def _watch(_services, _plan, timeout=None, entries=None, claim=None):
            given.append(timeout)

        with patch.object(docker_lifecycle, "_watch_ready", _watch):
            assert (
                docker_lifecycle.resume_watchers(
                    tools.deployment_records.load(), services=lambda _n: docker
                )
                == 1
            )
            for thread in threading.enumerate():
                if thread.name == f"native-ready-{plan.deployment_id}":
                    thread.join(2)
        assert given == [float(record["resume"]["ready_timeout"])]
        assert given[0] >= 60


class TestAStartThatCrashedBetweenCreateAndLaunchRecord:
    """Containers exist, ``started_at`` was never written."""

    def _abandoned(self, native, docker, *, with_container: bool):
        from datetime import datetime, timedelta, timezone

        plan = native.plan("qwen3-8b")
        if with_container:
            native.start(plan, docker=docker, wait=False)
        else:
            docker_lifecycle.persist_planned_record(plan, "starting")
        old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        tools.deployment_records.update(
            plan.deployment_id,
            status="starting",
            started_at=None,
            progress_at=old,
            created_at=old,
        )
        return plan

    def test_containers_that_exist_are_removed_and_the_record_says_so(
        self, native, docker
    ):
        plan = self._abandoned(native, docker, with_container=True)
        assert plan.container.name in [
            c.name for c in docker.client.containers.list(all=True)
        ]

        with _one_service(docker):
            native.list_deployments(docker=docker)

        record = native.get_deployment(plan.deployment_id)
        assert record["status"] == "error"
        assert "no container was launched" not in record["error_message"]
        assert plan.container.name in record["error_message"]
        assert plan.container.name not in [
            c.name for c in docker.client.containers.list(all=True)
        ]

    def test_no_containers_still_says_none_was_launched(self, native, docker):
        plan = self._abandoned(native, docker, with_container=False)
        with _one_service(docker):
            native.list_deployments(docker=docker)
        record = native.get_deployment(plan.deployment_id)
        assert record["status"] == "error"
        assert "no container was launched" in record["error_message"]

    def test_a_node_that_cannot_be_asked_leaves_the_record_for_the_next_pass(
        self, native, docker
    ):
        plan = self._abandoned(native, docker, with_container=False)
        with (
            _one_service(docker),
            patch.object(docker, "get_container_status", side_effect=OSError("down")),
        ):
            native.list_deployments(docker=docker)
        assert native.get_deployment(plan.deployment_id)["status"] == "starting"


class TestOrphanSweepAndRepeatedStops:
    def _stopped_with_orphan(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        with patch.object(docker_lifecycle, "_confirm_gone", return_value=False):
            record = native.stop_deployment(plan.deployment_id, docker=docker)
        assert record["orphans"], "the container was not confirmed gone"
        return plan

    @pytest.mark.usefixtures("runs_take_no_memory")
    def test_the_sweep_does_not_write_back_a_run_deleted_while_it_asked(
        self, native, docker
    ):
        plan = self._stopped_with_orphan(native, docker)
        other = native.plan("qwen3-8b")
        real = docker.get_container_status

        def _ask(name):
            # While the node is being asked: this run is deleted, another made.
            tools.deployment_records.delete(plan.deployment_id)
            native.start(other, docker=docker, wait=False)
            return {"status": "missing", "running": False}

        with patch.object(docker, "get_container_status", side_effect=_ask):
            native.sweep_orphans(services=lambda _n: docker)

        assert native.get_deployment(plan.deployment_id) is None
        assert native.get_deployment(other.deployment_id) is not None
        assert real  # the double stays patched only inside the block

    def test_the_sweep_clears_only_the_ranks_it_confirmed(self, native, docker):
        plan = self._stopped_with_orphan(native, docker)
        stored = tools.deployment_records.get(plan.deployment_id)
        extra = {**stored["orphans"][0], "container_name": "still-there", "rank": 1}
        tools.deployment_records.update(
            plan.deployment_id, orphans=[*stored["orphans"], extra]
        )

        def _ask(name):
            gone = name != "still-there"
            return {"status": "missing" if gone else "running", "running": not gone}

        with (
            patch.object(docker, "get_container_status", side_effect=_ask),
            patch.object(docker, "stop_container", return_value=False),
        ):
            cleared = native.sweep_orphans(services=lambda _n: docker)

        assert cleared == 1
        left = native.get_deployment(plan.deployment_id)["orphans"]
        assert [o["container_name"] for o in left] == ["still-there"]

    def test_a_retried_stop_keeps_the_logs_and_tells_the_timeline_once(
        self, native, docker
    ):
        plan = self._stopped_with_orphan(native, docker)
        before = tools.deployment_records.get(plan.deployment_id)
        assert before["final_logs"], "the first stop kept the engine's output"

        with patch.object(docker_lifecycle, "_confirm_gone", return_value=False):
            for _ in range(3):
                native.stop_deployment(plan.deployment_id, docker=docker)

        after = tools.deployment_records.get(plan.deployment_id)
        assert after["final_logs"] == before["final_logs"]
        assert after["stopped_at"] == before["stopped_at"]
        kinds = [kind for kind, _ in _events_of(plan.deployment_id)]
        assert kinds.count("deployment_stopped") == 1

    def test_a_rank_newly_found_unreachable_is_recorded_as_an_orphan(
        self, native, docker
    ):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        stopped = native.stop_deployment(plan.deployment_id, docker=docker)
        assert stopped["status"] == "stopped" and not stopped["orphans"]

        # A second stop asks the nodes again, and this time one rank is there
        # and cannot be confirmed gone: equal counts must not hide it.
        with (
            patch.object(docker_lifecycle, "_rank_confirmed_gone", return_value=False),
            patch.object(docker_lifecycle, "_confirm_gone", return_value=False),
        ):
            native.stop_deployment(plan.deployment_id, docker=docker)

        assert native.get_deployment(plan.deployment_id)["orphans"]

    def test_a_retried_stop_asks_only_the_ranks_still_outstanding(self, native, docker):
        plan = self._stopped_with_orphan(native, docker)
        asked: list[str] = []
        real = docker.stop_container

        def _record(name, timeout=30):
            asked.append(name)
            return real(name, timeout=timeout)

        with patch.object(docker, "stop_container", side_effect=_record):
            record = native.stop_deployment(plan.deployment_id, docker=docker)

        assert asked == [plan.container.name]
        assert record["orphans"] == []

    def test_a_second_stop_of_a_stopped_run_is_a_no_op(self, native, docker):
        plan = native.plan("qwen3-8b")
        native.start(plan, docker=docker, wait=True)
        first = native.stop_deployment(plan.deployment_id, docker=docker)
        events = len(_events_of(plan.deployment_id))

        second = native.stop_deployment(plan.deployment_id, docker=docker)

        assert second["stopped_at"] == first["stopped_at"]
        assert second["final_logs"] == first["final_logs"]
        assert len(_events_of(plan.deployment_id)) == events
