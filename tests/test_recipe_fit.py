"""Whether a recipe runs on the fleet this control plane has (#172).

The lab: an x86_64 workstation was offered every recipe, deployed one, waited
for its model to download, and then failed at the pull — the image had no
amd64 build. The node says its platform, the index says each image's, so the
answer is computed before anything moves.
"""

from __future__ import annotations

from unittest.mock import patch

from fastapi.testclient import TestClient

from spark_pulse.app import create_app
from spark_pulse.tools import recipe_fit
from spark_pulse.tools.recipe_fit import (
    RUNS,
    UNKNOWN,
    WONT_RUN,
    FleetNode,
    Variant,
    fit,
    platform_refusal,
)

DESKTOP = FleetNode("n-desk", "ark-desktop", "linux/amd64")
#: A platform no engine image is published for, so the end-to-end tests do not
#: depend on what the engine index carries today: amd64 stopped being one the
#: day vLLM, SGLang and llama.cpp were published multi-arch.
UNSERVED = FleetNode("n-rv", "rv-board", "linux/riscv64")
SPARK_A = FleetNode("n-a", "spark-a", "linux/arm64")
SPARK_B = FleetNode("n-b", "spark-b", "linux/arm64")
OLD_AGENT = FleetNode("n-old", "spark-old", "")

ARM_ONLY = Variant("vllm", "default", ("linux/arm64",))
MULTI = Variant("llama-cpp", "default", ("linux/arm64", "linux/amd64"))


def recipe(*engines: str, **over) -> dict:
    support = [
        {"engine": e, "supported": True, "reason": "", "enabled": True} for e in engines
    ]
    return {"id": "r", "engine_support": support, **over}


class TestTheVerdict:
    def test_an_arm64_image_does_not_run_on_an_x86_desktop(self):
        found = fit(recipe("vllm"), [DESKTOP], [ARM_ONLY])
        assert found.verdict == WONT_RUN
        assert found.reason == "no amd64 image for vllm"

    def test_a_multi_arch_image_runs_on_both(self):
        assert fit(recipe("llama-cpp"), [DESKTOP], [MULTI]).verdict == RUNS
        assert fit(recipe("llama-cpp"), [SPARK_A], [MULTI]).verdict == RUNS

    def test_one_engine_that_runs_is_enough_and_is_named(self):
        found = fit(recipe("vllm", "llama-cpp"), [DESKTOP], [ARM_ONLY, MULTI])
        assert found.verdict == RUNS
        assert found.engines == {"llama-cpp": ["default"]}

    def test_a_cluster_recipe_needs_that_many_nodes_of_the_right_platform(self):
        two = recipe("vllm", min_nodes=2, cluster_only=True)
        assert fit(two, [SPARK_A, SPARK_B], [ARM_ONLY]).verdict == RUNS
        # Two nodes, but only one the image runs on.
        mixed = fit(two, [SPARK_A, DESKTOP], [ARM_ONLY])
        assert mixed.verdict == WONT_RUN

    def test_too_few_nodes_is_said_first(self):
        found = fit(recipe("vllm", cluster_only=True), [DESKTOP], [ARM_ONLY])
        assert found.reason == "needs 2 nodes, 1 available"

    def test_an_unknown_platform_is_not_a_mismatch(self):
        assert fit(recipe("vllm"), [OLD_AGENT], [ARM_ONLY]).verdict == UNKNOWN

    def test_an_engine_that_cannot_run_the_recipe_says_why(self):
        refused = {
            "id": "r",
            "engine_support": [
                {
                    "engine": "sglang",
                    "supported": False,
                    "reason": "serves embedding",
                    "enabled": True,
                }
            ],
        }
        found = fit(refused, [SPARK_A], [ARM_ONLY])
        assert found.verdict == WONT_RUN
        assert found.reason == "sglang: serves embedding"

    def test_an_unpublished_variant_does_not_count(self):
        unpublished = Variant("llama-cpp", "default", ("linux/amd64",), usable=False)
        found = fit(recipe("llama-cpp"), [DESKTOP], [unpublished])
        assert found.verdict == WONT_RUN
        assert "no published image" in found.reason


class TestThePlanRefusal:
    def test_a_known_mismatch_is_refused_with_the_node_named(self):
        said = platform_refusal("vllm", "default", ["linux/arm64"], [DESKTOP])
        assert "linux/amd64 (ark-desktop)" in said
        assert "published for linux/arm64" in said

    def test_an_unknown_node_is_not_refused(self):
        assert platform_refusal("vllm", "default", ["linux/arm64"], [OLD_AGENT]) == ""

    def test_a_match_is_not_refused(self):
        assert (
            platform_refusal("llama-cpp", "default", MULTI.arch, [DESKTOP, SPARK_A])
            == ""
        )

    def test_the_plan_refuses_an_image_built_for_another_platform(self):
        """Before the download and the pull, not after them."""
        client = TestClient(create_app())
        recipe_id = next(
            r["id"]
            for r in client.get("/api/recipes").json()
            if r.get("engine") == "vllm" and not r.get("cluster_only")
        )
        with patch.object(
            recipe_fit, "platforms_of", lambda _nodes, _needed=1: [UNSERVED]
        ):
            response = client.post(
                "/api/deployments/plan", json={"recipe_id": recipe_id}
            )
        assert response.status_code == 400, response.text
        assert "no build for linux/riscv64 (rv-board)" in response.text


class TestTheApi:
    def test_every_listed_recipe_carries_a_fit(self):
        listed = TestClient(create_app()).get("/api/recipes").json()
        assert listed
        assert all(r["fit"]["verdict"] in (RUNS, UNKNOWN, WONT_RUN) for r in listed)

    def test_a_fleet_no_image_serves_is_told_which_recipes_do_not_run(self):
        with patch.object(recipe_fit, "fleet", lambda **_kw: [UNSERVED]):
            listed = TestClient(create_app()).get("/api/recipes").json()
        wont = [r for r in listed if r["fit"]["verdict"] == WONT_RUN]
        assert wont, "no engine is published for riscv64"
        assert any("riscv64" in r["fit"]["reason"] for r in wont)

    def test_one_recipe_carries_its_fit_too(self):
        client = TestClient(create_app())
        recipe_id = client.get("/api/recipes").json()[0]["id"]
        assert "fit" in client.get(f"/api/recipes/{recipe_id}").json()


# ── Memory (#173) ────────────────────────────────────────────────────────────

GB = 10**9
DESKTOP_12 = FleetNode("n-desk", "ark-desktop", "linux/amd64", 12 * 1024**3)
SPARK_120 = FleetNode("n-a", "spark-a", "linux/arm64", 120 * GB)
SPARK_B_120 = FleetNode("n-b", "spark-b", "linux/arm64", 120 * GB)


class TestTheMemoryFit:
    def test_a_model_bigger_than_the_card_will_not_run_and_says_by_how_much(self):
        found = fit(recipe("llama-cpp"), [DESKTOP_12], [MULTI], need_bytes=39 * GB)
        assert found.verdict == WONT_RUN
        assert found.reason == "needs ~39 GB, 13 GB on ark-desktop"
        # The platforms still said which engines run it.
        assert found.engines == {"llama-cpp": ["default"]}

    def test_within_ten_percent_is_tight(self):
        found = fit(recipe("llama-cpp"), [DESKTOP_12], [MULTI], need_bytes=12 * GB)
        assert found.verdict == recipe_fit.TIGHT
        assert "of 13 GB on ark-desktop" in found.reason

    def test_room_to_spare_runs(self):
        assert fit(recipe("llama-cpp"), [DESKTOP_12], [MULTI], 2 * GB).verdict == RUNS

    def test_a_need_nobody_could_size_leaves_the_platform_verdict(self):
        assert fit(recipe("llama-cpp"), [DESKTOP_12], [MULTI], None).verdict == RUNS

    def test_a_node_whose_memory_is_unknown_is_not_a_verdict(self):
        assert fit(recipe("llama-cpp"), [DESKTOP], [MULTI], 900 * GB).verdict == RUNS

    def test_a_cluster_recipe_splits_its_need_over_the_nodes_it_takes(self):
        two = recipe("vllm", min_nodes=2, cluster_only=True)
        nodes = [SPARK_120, SPARK_B_120]
        assert fit(two, nodes, [ARM_ONLY], need_bytes=200 * GB).verdict == RUNS
        over = fit(two, nodes, [ARM_ONLY], need_bytes=300 * GB)
        assert over.verdict == WONT_RUN
        assert over.reason == "needs ~150 GB per node, 120 GB on spark-b"

    def test_the_largest_node_decides_a_solo_recipe(self):
        found = recipe_fit.memory_fit(39 * GB, [DESKTOP_12, SPARK_120])
        assert found is None


class TestTheMemoryIsGatheredInTheBackground:
    def test_the_first_listing_waits_on_nothing_and_the_next_reads_it(self):
        import threading

        recipe_fit._cache.clear()
        release = threading.Event()

        def slow() -> int:
            release.wait(5)
            return 7

        assert recipe_fit._cached(("test", "slow"), slow) is None
        release.set()
        for _ in range(100):
            if recipe_fit._cached(("test", "slow"), slow) == 7:
                break
            threading.Event().wait(0.01)
        assert recipe_fit._cached(("test", "slow"), slow) == 7
        recipe_fit._cache.clear()

    def test_a_failure_is_unknown_not_an_error(self):
        import threading

        recipe_fit._cache.clear()

        def boom() -> int:
            raise OSError("no hub")

        recipe_fit._cached(("test", "boom"), boom)
        for thread in threading.enumerate():
            if thread.name.startswith("recipe-fit-test"):
                thread.join(2)
        assert recipe_fit._cached(("test", "boom"), boom) is None
        recipe_fit._cache.clear()

    def test_a_listing_carries_the_memory_verdict(self, monkeypatch):
        # An arm64 node, so the bundled (arm64) engines pass on platform and
        # memory is what decides.
        small = FleetNode("n-s", "spark-small", "linux/arm64", 12 * 1024**3)
        monkeypatch.setattr(recipe_fit, "fleet", lambda **_kw: [small])
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda _r: 900 * GB)
        listed = TestClient(create_app()).get("/api/recipes").json()
        assert any(
            r["fit"]["reason"] == "needs ~900 GB, 13 GB on spark-small" for r in listed
        )


def test_a_listed_gguf_is_sized_by_the_file_it_loads(monkeypatch, tmp_path):
    """Not by every packing in its repository: a 20 GB model read as 129 GB."""
    from spark_pulse.tools import recipe_sources

    recipe_fit._cache.clear()
    asked: list = []
    monkeypatch.setattr(
        recipe_fit,
        "_loaded_weights",
        lambda repo, patterns: asked.append(patterns) or 1,
    )
    path = tmp_path / "x.yaml"
    path.write_text(
        "recipe_version: '2'\nname: X\nmodel: org/x-GGUF\nengine: llama-cpp\n"
        "engines:\n  llama-cpp:\n    args: --hf-file x-Q4.gguf\n"
    )
    parsed = recipe_sources.parse_file(path, "oci-x")
    assert parsed is not None
    entry = recipe_sources.summarize(
        recipe_sources.to_payload(parsed, "oci-x", "x"), False
    )
    assert recipe_fit.recipe_need(entry) == 1 + recipe_fit.RUNTIME_OVERHEAD_BYTES
    assert asked == [["x-Q4.gguf", "*/x-Q4.gguf"]]


class TestARecipeThatSaysWhatItTakes:
    """`engines.<name>.memory_gib` wins over the sum of the repository's weights.

    The lab: FLUX.2 dev, LTX-2.5 and both Wan 2.2 A14B recipes were listed
    "won't run" on a GB10 by the size of their repositories' weight files —
    text encoders, a VAE, and the transformer more than once — while two of
    them were running on it.
    """

    def _no_hub(self, monkeypatch):
        from spark_pulse import tools

        asked: list[str] = []
        monkeypatch.setattr(
            tools.models,
            "estimate_size",
            lambda model, *_a, **_k: asked.append(model) or 0,
        )
        monkeypatch.setattr(
            tools.models,
            "weight_listing",
            lambda model, *_a, **_k: asked.append(model) or None,
        )
        return asked

    def _stated(self, **over) -> dict:
        return {
            "id": "oci-flux.2-dev",
            "model": "black-forest-labs/FLUX.2-dev",
            "engine": "vllm",
            "engine_specs": {"vllm": {"memory_gib": 96}},
            **over,
        }

    def test_the_stated_figure_is_the_need_and_the_hub_is_not_asked(self, monkeypatch):
        recipe_fit._cache.clear()
        asked = self._no_hub(monkeypatch)

        need = recipe_fit.recipe_need(self._stated())

        # Nothing added: the figure is the whole of what a node loses.
        assert need == 96 * 2**30
        assert asked == [] and not recipe_fit._cache

    def test_a_listing_entry_carries_the_figure_without_the_engine_blocks(
        self, monkeypatch, tmp_path
    ):
        from spark_pulse.tools import recipe_sources

        recipe_fit._cache.clear()
        asked = self._no_hub(monkeypatch)
        path = tmp_path / "x.yaml"
        path.write_text(
            "recipe_version: '2'\nname: X\nmodel: org/x\nengine: vllm\n"
            "engines:\n  vllm:\n    memory_gib: 96\n"
        )
        parsed = recipe_sources.parse_file(path, "oci-x")
        assert parsed is not None
        entry = recipe_sources.summarize(
            recipe_sources.to_payload(parsed, "oci-x", "x"), False
        )

        assert "engine_specs" not in entry
        assert recipe_fit.recipe_need(entry) == 96 * 2**30
        assert asked == []

    def test_it_runs_where_the_weights_estimate_said_it_would_not(self):
        need = recipe_fit.recipe_need(self._stated())
        spark = FleetNode("n-a", "spark-a", "linux/arm64", 113 * 2**30)

        assert fit(recipe("vllm"), [spark], [ARM_ONLY], need).verdict == RUNS
        # The repository's weight files summed past the node.
        assert fit(recipe("vllm"), [spark], [ARM_ONLY], 180 * GB).verdict == WONT_RUN

    def test_a_stated_figure_that_cannot_fit_still_will_not_run(self):
        need = recipe_fit.recipe_need(
            self._stated(engine_specs={"vllm": {"memory_gib": 150}})
        )
        spark = FleetNode("n-a", "spark-a", "linux/arm64", 113 * 2**30)

        found = fit(recipe("vllm"), [spark], [ARM_ONLY], need)

        assert found.verdict == WONT_RUN
        assert found.reason == "needs ~161 GB, 121 GB on spark-a"

    def test_the_figure_is_a_nodes_worth_on_a_recipe_that_spans_two(self):
        two = self._stated(min_nodes=2, cluster_only=True)

        assert recipe_fit.recipe_need(two) == 2 * 96 * 2**30

    def test_another_engines_figure_is_not_this_engines(self, monkeypatch):
        recipe_fit._cache.clear()
        asked = self._no_hub(monkeypatch)
        other = self._stated(engine_specs={"sglang": {"memory_gib": 96}})

        # No figure for the engine it would run on: estimated, as before, and
        # the first listing waits on nothing.
        assert recipe_fit.recipe_need(other) is None
        for thread in __import__("threading").enumerate():
            if thread.name.startswith("recipe-fit-weights"):
                thread.join(2)
        assert asked and set(asked) == {"black-forest-labs/FLUX.2-dev"}
        recipe_fit._cache.clear()


class TestTheDiskSizeIsWhatARunDownloads:
    """`download_bytes`: the model's weight files, a draft model and a projector."""

    HUB = {
        ("org/model", ("*.safetensors",)): 16 * GB,
        ("org/model", ("*.bin",)): 30 * GB,  # the same weights twice: never added
        ("org/draft", ("*.safetensors",)): GB,
        ("org/model-GGUF", ("mmproj-f16.gguf", "*/mmproj-f16.gguf")): GB // 2,
        ("org/model-GGUF", ("*.gguf",)): 40 * GB,
    }

    def _hub(self, monkeypatch, hub=None):
        from spark_pulse import tools

        table = self.HUB if hub is None else hub
        monkeypatch.setattr(recipe_fit, "_cached", lambda _key, gather: gather())
        monkeypatch.setattr(
            tools.models,
            "estimate_size",
            lambda repo, _source, _rev=None, patterns=None: table.get(
                (repo, tuple(patterns or ())), 0
            ),
        )

    def test_a_draft_model_named_in_the_speculative_config_is_added(self, monkeypatch):
        self._hub(monkeypatch)
        recipe = {
            "model": "org/model",
            "args": """--speculative-config '{{"method":"mtp","model":"org/draft"}}' --port {port}""",
        }
        found = recipe_fit.download_fields(recipe)
        assert found["download_bytes"] == 17 * GB
        assert [
            (p["role"], p["repo"], p["bytes"]) for p in found["download_parts"]
        ] == [
            ("model", "org/model", 16 * GB),
            ("draft", "org/draft", GB),
        ]

    def test_a_speculative_method_without_a_model_adds_nothing(self, monkeypatch):
        self._hub(monkeypatch)
        recipe = {
            "model": "org/model",
            "args": '--speculative-config \'{"method":"mtp","num_speculative_tokens":2}\'',
        }
        assert recipe_fit.download_fields(recipe)["download_bytes"] == 16 * GB

    def test_a_projector_is_a_file_of_the_models_repository(self, monkeypatch):
        self._hub(monkeypatch)
        recipe = {"model": "org/model-GGUF", "args": "--mmproj-file mmproj-f16.gguf"}
        found = recipe_fit.download_fields(recipe)
        assert found["download_bytes"] == 40 * GB + GB // 2
        assert found["download_parts"][-1] == {
            "role": "mmproj",
            "repo": "org/model-GGUF",
            "bytes": GB // 2,
        }

    def test_a_part_nobody_could_size_leaves_the_total_unknown(self, monkeypatch):
        self._hub(monkeypatch, {("org/model", ("*.safetensors",)): 16 * GB})
        recipe = {"model": "org/model", "args": "--speculative-model org/gated-draft"}
        found = recipe_fit.download_fields(recipe)
        assert found["download_bytes"] is None
        assert found["download_parts"][1] == {
            "role": "draft",
            "repo": "org/gated-draft",
            "bytes": None,
        }

    SHARDS = ["model-00047-of-00048.safetensors", "model-00048-of-00048.safetensors"]

    def test_a_repository_the_recipe_names_is_added_with_its_patterns(self):
        recipe = {
            "model": "org/model",
            "downloads": [
                {"repo": "org/original", "patterns": self.SHARDS},
                {"repo": "org/whole"},
            ],
        }
        assert recipe_fit.download_plan(recipe)[1:] == [
            {"role": "extra", "repo": "org/original", "patterns": self.SHARDS},
            {"role": "extra", "repo": "org/whole", "patterns": []},
        ]

    def test_naming_the_models_own_repository_adds_nothing(self):
        recipe = {"model": "org/model", "downloads": [{"repo": "org/model"}]}
        assert [p["role"] for p in recipe_fit.download_plan(recipe)] == ["model"]

    def test_a_malformed_item_adds_nothing(self):
        for downloads in (
            ["org/original"],
            [{"patterns": self.SHARDS}],
            [{"repo": "not-a-repository-id"}],
            [{"repo": None}],
            {"repo": "org/original"},
            "org/original",
        ):
            recipe = {"model": "org/model", "downloads": downloads}
            assert [p["role"] for p in recipe_fit.download_plan(recipe)] == ["model"]

    def test_a_draft_and_a_named_repository_are_each_listed_once(self):
        recipe = {
            "model": "org/model",
            "args": "--speculative-model org/draft",
            "downloads": [
                {"repo": "org/draft"},
                {"repo": "org/original", "patterns": self.SHARDS},
                {"repo": "org/original"},
            ],
        }
        assert [(p["role"], p["repo"]) for p in recipe_fit.download_plan(recipe)] == [
            ("model", "org/model"),
            ("draft", "org/draft"),
            ("extra", "org/original"),
        ]

    def test_a_named_repository_is_part_of_the_size(self, monkeypatch):
        hub = {**self.HUB, ("org/original", tuple(self.SHARDS)): 9 * GB}
        self._hub(monkeypatch, hub)
        recipe = {
            "model": "org/model",
            "downloads": [{"repo": "org/original", "patterns": self.SHARDS}],
        }
        found = recipe_fit.download_fields(recipe)
        assert found["download_bytes"] == 25 * GB
        assert found["download_parts"][1] == {
            "role": "extra",
            "repo": "org/original",
            "bytes": 9 * GB,
        }

    def test_a_named_repository_nobody_could_size_leaves_the_total_unknown(
        self, monkeypatch
    ):
        self._hub(monkeypatch)
        recipe = {"model": "org/model", "downloads": [{"repo": "org/gated"}]}
        found = recipe_fit.download_fields(recipe)
        assert found["download_bytes"] is None
        assert found["download_parts"][1]["bytes"] is None

    def test_the_listing_carries_the_size_and_not_the_plan(self, monkeypatch):
        self._hub(monkeypatch)
        listed = recipe_fit.annotate(
            [
                {
                    "id": "x",
                    "model": "org/model",
                    "download_plan": [
                        {"role": "model", "repo": "org/model", "patterns": []}
                    ],
                }
            ]
        )[0]
        assert "download_plan" not in listed
        assert listed["download_bytes"] == 16 * GB
