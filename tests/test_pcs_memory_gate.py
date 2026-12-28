"""A run whose weights alone are more than a node has is refused by the plan,
the pre-flight and the deploy alike, with the numbers, before anything is
pulled. Nothing is refused on an estimate, an unknown, an offload or a node
the model is spread over.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spark_pulse.app import create_app
from spark_pulse.tools import recipe_fit

GIB = 2**30
RECIPE = "bundled/qwen2.5-0.5b-instruct"
LISTINGS = json.loads(
    (Path(__file__).parent / "fixtures" / "hub_listings" / "listings.json").read_text()
)


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture(autouse=True)
def _fresh_cache():
    recipe_fit._cache.clear()


def _sized(monkeypatch, *, node_gib, weights_gib, stated_gib=None):
    monkeypatch.setattr(
        recipe_fit,
        "node_capacity",
        lambda *a, **k: int(node_gib * GIB) if node_gib is not None else None,
    )
    monkeypatch.setattr(
        recipe_fit,
        "_loaded_weights",
        lambda *a, **k: int(weights_gib * GIB) if weights_gib is not None else None,
    )
    monkeypatch.setattr(
        recipe_fit,
        "_stated_need",
        lambda recipe: int(stated_gib * GIB) if stated_gib else None,
    )


def _asks(client, **body):
    body.setdefault("recipe_id", RECIPE)
    return (
        client.post("/api/deployments/plan", json=body),
        client.post("/api/preflight/run", json=body),
        client.post("/api/deployments", json=body),
    )


class TestWhichFilesAreTheWeights:
    """Real listings (names and sizes) of public repositories."""

    def pick(self, repo, patterns=(), use_index=True):
        entry = LISTINGS[repo]
        files = [(p, z) for p, z in entry["files"]]
        index = entry["index"] if use_index else None
        return recipe_fit.select_weights(files, index, list(patterns))

    def total(self, repo, keep):
        return sum(z for p, z in LISTINGS[repo]["files"] if keep(p))

    @pytest.mark.parametrize("use_index", [True, False])
    def test_gpt_oss_120b_is_the_root_shards_not_the_original_copy(self, use_index):
        got = self.pick("openai/gpt-oss-120b", use_index=use_index)
        assert got == self.total(
            "openai/gpt-oss-120b",
            lambda p: "/" not in p and p.endswith(".safetensors"),
        )
        assert 60 * GIB < got < 62 * GIB  # not the 121 GiB the sum of both read as

    @pytest.mark.parametrize("use_index", [True, False])
    def test_a_consolidated_copy_beside_the_shards_is_not_counted(self, use_index):
        repo = "mistralai/Mistral-7B-Instruct-v0.3"
        got = self.pick(repo, use_index=use_index)
        assert got == self.total(
            repo, lambda p: p.startswith("model-") and p.endswith(".safetensors")
        )
        assert got < 14 * GIB

    @pytest.mark.parametrize("use_index", [True, False])
    @pytest.mark.parametrize(
        "repo",
        ["Qwen/Qwen3.8-27B", "Qwen/Qwen3.5-35B-A3B-FP8", "Qwen/Qwen2.5-0.5B-Instruct"],
    )
    def test_the_bundled_recipes_models_are_all_their_shards(self, repo, use_index):
        assert self.pick(repo, use_index=use_index) == self.total(
            repo, lambda p: p.endswith(".safetensors")
        )

    def test_a_pytorch_bin_repository_is_the_bin(self):
        assert self.pick("BAAI/bge-m3") == self.total(
            "BAAI/bge-m3", lambda p: p == "pytorch_model.bin"
        )

    def test_a_gguf_is_the_one_file_the_recipe_names(self):
        repo = "Qwen/Qwen2.5-0.5B-Instruct-GGUF"
        name = "qwen2.5-0.5b-instruct-q8_0.gguf"
        assert self.pick(repo, [name, f"*/{name}"]) == self.total(
            repo, lambda p: p == name
        )

    def test_several_packings_and_none_named_is_unknown_not_their_sum(self):
        assert self.pick("Qwen/Qwen2.5-0.5B-Instruct-GGUF") is None

    def test_a_split_gguf_is_its_whole_set(self):
        files = [(f"m-Q4-0000{i}-of-00003.gguf", 10 * GIB) for i in (1, 2, 3)]
        files.append(("m-Q8-00001-of-00001.gguf", 40 * GIB))
        assert recipe_fit.select_weights(files, None, ["m-Q4-*.gguf"]) == 30 * GIB

    def test_an_index_naming_a_shard_the_listing_lacks_falls_back_to_the_root(self):
        files = [
            ("model-00001-of-00002.safetensors", 5),
            ("model-00002-of-00002.safetensors", 5),
        ]
        assert (
            recipe_fit.select_weights(files, ["model-00003-of-00002.safetensors"], [])
            == 10
        )


class TestAWeightsOnlyOverflowIsRefused:
    def test_all_three_answer_the_same_with_the_numbers(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=17, weights_gib=58)

        answers = _asks(client)

        assert [r.status_code for r in answers] == [400, 400, 400], [
            r.text for r in answers
        ]
        plan, preflight, create = (r.json()["detail"] for r in answers)
        # One sentence in all three; the plan and the create carry the figures
        # apart too, for the page and its "Deploy anyway".
        assert plan == create
        assert plan["message"] == preflight
        assert "will not fit here by memory" in preflight
        assert "62 GB" in preflight and "18 GB" in preflight
        assert "skip_memory_fit" in preflight
        assert "62 GB" in create["memory_fit"]["reason"]
        assert "skip_memory_fit" not in create["memory_fit"]["reason"]

    def test_it_is_refused_with_a_model_that_is_not_downloaded_too(
        self, client, monkeypatch
    ):
        _sized(monkeypatch, node_gib=17, weights_gib=58)
        answers = _asks(client, allow_missing_model=True)
        assert [r.status_code for r in answers] == [400, 400, 400]

    def test_a_stated_figure_refuses_when_the_files_are_not_known(
        self, client, monkeypatch
    ):
        _sized(monkeypatch, node_gib=17, weights_gib=None, stated_gib=58)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 400
        )

    def test_nothing_is_started_by_the_refusal(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=17, weights_gib=58)
        before = client.get("/api/deployments").json()
        client.post("/api/deployments", json={"recipe_id": RECIPE})
        assert client.get("/api/deployments").json() == before


class TestTheWayThrough:
    def test_skip_memory_fit_plans_it_with_the_warning(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=17, weights_gib=58)
        plan = client.post(
            "/api/deployments/plan", json={"recipe_id": RECIPE, "skip_memory_fit": True}
        )
        assert plan.status_code == 200, plan.text
        assert any("memory:" in w and "62 GB" in w for w in plan.json()["warnings"])

    def test_the_preflight_and_the_deploy_take_the_same_field(
        self, client, monkeypatch
    ):
        _sized(monkeypatch, node_gib=17, weights_gib=58)
        body = {"recipe_id": RECIPE, "skip_memory_fit": True}
        assert client.post("/api/preflight/run", json=body).status_code == 200
        assert client.post("/api/deployments", json=body).status_code != 400

    def test_the_mcp_tools_offer_it(self):
        from spark_pulse import mcp_tools

        for name in ("plan_deployment", "run_preflight", "create_deployment"):
            tool = next(t for t in mcp_tools.TOOLS if t.name == name)
            assert "skip_memory_fit" in tool.properties


class TestAnEstimateHasNotTheLastWord:
    def test_weights_that_fit_with_the_overhead_over_are_a_warning(
        self, client, monkeypatch
    ):
        _sized(monkeypatch, node_gib=15, weights_gib=14)  # 14 + 2 overhead > 15

        plan = client.post("/api/deployments/plan", json={"recipe_id": RECIPE})

        assert plan.status_code == 200, plan.text
        assert any("estimate" in w for w in plan.json()["warnings"])

    def test_the_check_is_a_warning_and_not_a_refusal(self, monkeypatch):
        _sized(monkeypatch, node_gib=15, weights_gib=14)
        check = recipe_fit.memory_check({"id": "x", "model": "a/b"}, [])
        assert not check.refuse and "estimate" in check.warn

    def test_an_unknown_node_memory_never_blocks(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=None, weights_gib=500)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )

    def test_an_unknown_model_size_never_blocks(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=8, weights_gib=None)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )

    def test_a_fit_is_silent(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=96, weights_gib=20)
        plan = client.post("/api/deployments/plan", json={"recipe_id": RECIPE})
        assert plan.status_code == 200
        assert not any("memory:" in w for w in plan.json()["warnings"])


class TestAnOffloadIsNeverRefusedOnTheCardAlone:
    @pytest.mark.parametrize(
        "args",
        [
            ["-ngl", "20"],
            ["--n-cpu-moe=30"],
            ["--cpu-offload-gb", "40"],
            ["--n-gpu-layers", "10"],
        ],
    )
    def test_it_warns(self, monkeypatch, args):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        check = recipe_fit.memory_check(
            {"id": "x", "model": "a/b"}, [], extra_args=args
        )
        assert not check.refuse and "offloads" in check.warn

    def test_the_recipes_own_arguments_count_too(self, monkeypatch):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        monkeypatch.setattr(
            recipe_fit, "_args_tokens", lambda r: ["--cpu-offload-gb", "40"]
        )
        check = recipe_fit.memory_check({"id": "x", "model": "a/b"}, [])
        assert not check.refuse and check.warn

    def test_without_it_the_same_run_is_refused(self, monkeypatch):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        assert recipe_fit.memory_check({"id": "x", "model": "a/b"}, []).refuse


class TestOnlineQuantisationMakesTheListedSizeAnEstimate:
    @pytest.mark.parametrize(
        "args",
        [
            ["--quantization", "fp8"],
            ["--quantization=fp8"],
            ["-q", "bitsandbytes"],
            ["--load-in-4bit"],
            ["--load-format", "bitsandbytes"],
            ["--torchao-config", "int8wo"],
        ],
    )
    def test_it_warns_and_does_not_refuse(self, monkeypatch, args):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        check = recipe_fit.memory_check(
            {"id": "x", "model": "a/b"}, [], extra_args=args
        )
        assert not check.refuse and "quantises the model while loading" in check.warn

    def test_the_recipes_own_arguments_count(self, monkeypatch):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        monkeypatch.setattr(
            recipe_fit, "_args_tokens", lambda r: ["--quantization", "fp8"]
        )
        assert not recipe_fit.memory_check({"id": "x", "model": "a/b"}, []).refuse

    @pytest.mark.parametrize(
        "name", ["awq", "gptq", "modelopt", "mxfp4", "compressed-tensors"]
    )
    def test_a_checkpoint_already_in_that_format_is_the_listed_size(
        self, monkeypatch, name
    ):
        _sized(monkeypatch, node_gib=24, weights_gib=60)
        check = recipe_fit.memory_check(
            {"id": "x", "model": "a/b"}, [], extra_args=["--quantization", name]
        )
        assert check.refuse


class TestTheNodesTheModelIsSpreadOver:
    def _two_nodes(self, monkeypatch, sizes):
        monkeypatch.setattr(
            recipe_fit, "node_capacity", lambda node_id, *a, **k: sizes[node_id]
        )
        monkeypatch.setattr(
            recipe_fit,
            "platforms_of",
            lambda addresses, needed=1: [
                recipe_fit.FleetNode(n, n) for n in list(sizes)[: max(needed, 1)]
            ],
        )
        monkeypatch.setattr(
            "spark_pulse.tools.node_registry.admitted_nodes", lambda: []
        )

    def test_a_recipe_with_no_min_nodes_run_on_two_is_judged_per_node(
        self, monkeypatch
    ):
        self._two_nodes(monkeypatch, {"a": 121 * GIB, "b": 121 * GIB})
        monkeypatch.setattr(recipe_fit, "_loaded_weights", lambda *a, **k: 150 * GIB)
        monkeypatch.setattr(recipe_fit, "_stated_need", lambda r: None)
        recipe = {"id": "x", "model": "a/b"}  # nothing says it is a cluster recipe

        assert recipe_fit.nodes_needed(recipe) == 1
        assert not recipe_fit.memory_check(recipe, ["a", "b"], spread=2).refuse
        # The same recipe on one node is what does not fit.
        assert recipe_fit.memory_check(recipe, ["a"], spread=1).refuse

    def test_one_node_that_is_too_small_decides(self, monkeypatch):
        self._two_nodes(monkeypatch, {"a": 100 * GIB, "b": 40 * GIB})
        monkeypatch.setattr(recipe_fit, "_loaded_weights", lambda *a, **k: 120 * GIB)
        monkeypatch.setattr(recipe_fit, "_stated_need", lambda r: None)

        check = recipe_fit.memory_check(
            {"id": "x", "model": "a/b"}, ["a", "b"], spread=2
        )

        assert "per node" in check.refuse and "43 GB on b" in check.refuse


class TestTheOperatorsOwnSizing:
    def test_a_stated_figure_is_not_held_against_a_smaller_context(self, monkeypatch):
        _sized(monkeypatch, node_gib=16, weights_gib=6, stated_gib=40)
        recipe = {"id": "x", "model": "a/b"}

        # The recipe's 40 GiB was for its own context: a warning at most.
        assert not recipe_fit.memory_check(recipe, [], params={}).refuse
        assert not recipe_fit.memory_check(
            recipe, [], params={"max_model_len": 4096}
        ).warn
        assert not recipe_fit.memory_check(
            recipe, [], extra_args=["--max-model-len", "4096"]
        ).warn

    def test_an_explicit_fraction_is_what_the_run_may_take(self, monkeypatch):
        _sized(monkeypatch, node_gib=16, weights_gib=10)
        recipe = {"id": "x", "model": "a/b"}

        assert not recipe_fit.memory_check(
            recipe, [], params={"gpu_memory_utilization": 0.9}
        ).refuse
        refused = recipe_fit.memory_check(
            recipe, [], params={"gpu_memory_utilization": 0.4}
        )
        assert "needs ~" in refused.refuse

    def test_a_fraction_that_is_not_one_is_ignored(self, monkeypatch):
        _sized(monkeypatch, node_gib=16, weights_gib=10)
        assert not recipe_fit.memory_check(
            {"id": "x", "model": "a/b"}, [], params={"gpu_memory_utilization": 7}
        ).refuse


class TestASparkIsJudgedAsTheListingJudgesIt:
    def test_a_unified_pool_less_the_reserve_is_what_it_has(self, monkeypatch):
        _sized(monkeypatch, node_gib=119, weights_gib=90)
        assert (
            recipe_fit.memory_check({"id": "x", "model": "a/b"}, [])
            == recipe_fit.MemoryCheck()
        )
