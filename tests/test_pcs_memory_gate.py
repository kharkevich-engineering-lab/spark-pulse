"""A recipe the listing says will not run by memory is refused by the plan, the
pre-flight and the deploy alike, with the numbers, before anything is pulled.

The listing's own verdict (``recipe_fit.memory_fit``) over the nodes the run
targets; an unknown never refuses, and neither does a run the operator sized.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spark_pulse.app import create_app
from spark_pulse.tools import recipe_fit

GIB = 2**30
RECIPE = "bundled/qwen2.5-0.5b-instruct"


@pytest.fixture
def client():
    return TestClient(create_app())


def _sized(monkeypatch, *, node_gib: float | None, need_gib: float | None):
    monkeypatch.setattr(
        recipe_fit,
        "node_capacity",
        lambda *a, **k: int(node_gib * GIB) if node_gib is not None else None,
    )
    monkeypatch.setattr(
        recipe_fit,
        "recipe_need",
        lambda recipe, wait=0.0, estimate=False: (
            int(need_gib * GIB) if need_gib is not None else None
        ),
    )


def _asks(client, **body):
    body.setdefault("recipe_id", RECIPE)
    return (
        client.post("/api/deployments/plan", json=body),
        client.post("/api/preflight/run", json=body),
        client.post("/api/deployments", json=body),
    )


class TestAWontRunRecipeIsRefused:
    def test_all_three_answer_the_same_with_the_numbers(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=17, need_gib=58)

        answers = _asks(client)

        details = {r.json().get("detail") for r in answers}
        assert [r.status_code for r in answers] == [400, 400, 400], [
            r.text for r in answers
        ]
        assert len(details) == 1
        (detail,) = details
        assert "will not fit here by memory" in detail
        assert "62 GB" in detail and "18 GB" in detail

    def test_it_is_refused_with_a_model_that_is_not_downloaded_too(
        self, client, monkeypatch
    ):
        _sized(monkeypatch, node_gib=17, need_gib=58)

        answers = _asks(client, allow_missing_model=True)

        assert [r.status_code for r in answers] == [400, 400, 400]
        assert all("by memory" in r.json()["detail"] for r in answers)

    def test_nothing_is_started_by_the_refusal(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=17, need_gib=58)
        before = client.get("/api/deployments").json()

        client.post("/api/deployments", json={"recipe_id": RECIPE})

        assert client.get("/api/deployments").json() == before


class TestWhatIsNeverRefused:
    def test_a_recipe_that_fits_is_planned(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=96, need_gib=20)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )

    def test_an_unknown_node_memory_never_blocks(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=None, need_gib=500)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )

    def test_an_unknown_model_size_never_blocks(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=8, need_gib=None)
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )

    def test_a_tight_fit_is_not_a_refusal(self, client, monkeypatch):
        _sized(monkeypatch, node_gib=20, need_gib=19)  # within 10%: tight
        assert (
            client.post("/api/deployments/plan", json={"recipe_id": RECIPE}).status_code
            == 200
        )


class TestTheOperatorsOwnSizing:
    def test_a_smaller_context_that_fits_is_judged_on_the_weights(self, monkeypatch):
        """The recipe's stated figure was for its own context; a caller who set
        another is held to the weights, which is what ``estimate`` asks for."""
        seen: list[bool] = []

        def need(recipe, wait=0.0, estimate=False):
            seen.append(estimate)
            return 6 * GIB if estimate else 40 * GIB

        monkeypatch.setattr(recipe_fit, "recipe_need", need)
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 16 * GIB)
        recipe = {"id": "x", "model": "a/b"}

        assert recipe_fit.memory_refusal(recipe, [], params={}) != ""
        assert (
            recipe_fit.memory_refusal(recipe, [], params={"max_model_len": 4096}) == ""
        )
        assert (
            recipe_fit.memory_refusal(
                recipe, [], extra_args=["--max-model-len", "4096"]
            )
            == ""
        )
        assert seen == [False, True, True]

    def test_an_explicit_fraction_is_what_the_run_may_take(self, monkeypatch):
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 10 * GIB)
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 16 * GIB)
        recipe = {"id": "x", "model": "a/b"}

        assert (
            recipe_fit.memory_refusal(
                recipe, [], params={"gpu_memory_utilization": 0.9}
            )
            == ""
        )
        refused = recipe_fit.memory_refusal(
            recipe, [], params={"gpu_memory_utilization": 0.4}
        )
        assert "needs ~" in refused

    def test_a_fraction_that_is_not_one_is_ignored(self, monkeypatch):
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 10 * GIB)
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 16 * GIB)
        recipe = {"id": "x", "model": "a/b"}

        assert (
            recipe_fit.memory_refusal(recipe, [], params={"gpu_memory_utilization": 7})
            == ""
        )


class TestAClusterRecipeIsJudgedPerNode:
    def test_the_need_is_split_over_the_nodes_the_recipe_spans(self, monkeypatch):
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 120 * GIB)
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 100 * GIB)
        monkeypatch.setattr(recipe_fit, "nodes_needed", lambda recipe: 2)
        monkeypatch.setattr(
            recipe_fit,
            "platforms_of",
            lambda addresses, needed=1: [
                recipe_fit.FleetNode("a", "a"),
                recipe_fit.FleetNode("b", "b"),
            ],
        )
        monkeypatch.setattr(
            "spark_pulse.tools.node_registry.admitted_nodes", lambda: []
        )

        # 120 GiB over two nodes is 60 each, on nodes of 100: it fits.
        assert recipe_fit.memory_refusal({"id": "x", "model": "a/b"}, ["a", "b"]) == ""

        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 260 * GIB)
        refused = recipe_fit.memory_refusal({"id": "x", "model": "a/b"}, ["a", "b"])
        assert "per node" in refused and "140 GB" in refused

    def test_one_node_that_is_too_small_decides(self, monkeypatch):
        sizes = {"a": 100 * GIB, "b": 40 * GIB}
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 120 * GIB)
        monkeypatch.setattr(
            recipe_fit, "node_capacity", lambda node_id, *a, **k: sizes[node_id]
        )
        monkeypatch.setattr(recipe_fit, "nodes_needed", lambda recipe: 2)
        monkeypatch.setattr(
            recipe_fit,
            "platforms_of",
            lambda addresses, needed=1: [
                recipe_fit.FleetNode("a", "a"),
                recipe_fit.FleetNode("b", "b"),
            ],
        )
        monkeypatch.setattr(
            "spark_pulse.tools.node_registry.admitted_nodes", lambda: []
        )

        assert "43 GB on b" in recipe_fit.memory_refusal(
            {"id": "x", "model": "a/b"}, ["a", "b"]
        )


class TestASparkIsJudgedAsTheListingJudgesIt:
    def test_a_unified_pool_less_the_reserve_is_what_it_has(self, monkeypatch):
        # node_capacity is what the listing reads: 128 GiB less the reserve.
        monkeypatch.setattr(recipe_fit, "recipe_need", lambda *a, **k: 90 * GIB)
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 119 * GIB)
        assert recipe_fit.memory_refusal({"id": "x", "model": "a/b"}, []) == ""
