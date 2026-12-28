"""A run that names no node goes where it fits (node_choice), once, and says why."""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

import spark_pulse.tools  # noqa: F401
from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry

RECIPE = "bundled/qwen2.5-0.5b-instruct"


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
def client():
    return TestClient(create_app())


def _plan(client, **body):
    return client.post("/api/deployments/plan", json={"recipe_id": RECIPE, **body})


def _create(client, name, **body):
    return client.post(
        "/api/deployments", json={"recipe_id": RECIPE, "name": name, **body}
    )


def _address(label):
    return next(n.address for n in mock_registry.list_nodes() if n.label == label)


class TestThePreview:
    def test_an_empty_fleet_of_equals_goes_to_the_control_node(self, client):
        placement = _plan(client).json()["placement"]
        assert placement["automatic"] is True
        assert placement["labels"] == ["spark-01"]
        assert placement["reason"].startswith("spark-01:")
        assert {c["label"] for c in placement["candidates"]} == {"spark-01", "spark-02"}

    def test_a_node_named_is_not_placed(self, client):
        body = _plan(client, nodes=[_address("spark-02")]).json()
        assert body.get("placement") is None
        assert body["nodes"] == [_address("spark-02")]

    def test_the_control_node_named_alone_plans_like_the_unnamed_run(self, client):
        unnamed = _plan(client, nodes=[]).json()
        named = _plan(client, nodes=[_address("spark-01")]).json()
        assert named["nodes"] == unnamed["nodes"] == []
        assert named["warnings"] == unnamed["warnings"]
        assert named["readiness_url"] == unnamed["readiness_url"]

    def test_the_run_goes_where_the_room_is(self, client):
        assert _create(client, "first").json()["nodes"] in (None, [])
        placement = _plan(client).json()["placement"]
        assert placement["labels"] == ["spark-02"]
        left = {c["label"]: c["left_bytes"] for c in placement["candidates"]}
        assert left["spark-02"] > left["spark-01"]


class TestAClusterRun:
    def test_a_shape_that_spans_two_nodes_takes_the_control_node_then_the_peer(
        self, client
    ):
        placement = _plan(client, params={"tensor_parallel": 2}).json()["placement"]
        assert placement["labels"] == ["spark-01", "spark-02"]
        assert placement["nodes"][0] == _address("spark-01")


class TestTheCreate:
    def test_the_answer_and_the_record_say_which_node_and_why(self, client):
        _create(client, "first")
        created = _create(client, "second").json()
        assert created["nodes"] == [_address("spark-02")]
        assert created["placement"]["nodes"] == ["spark-02"]
        assert created["placement"]["reason"].startswith("spark-02:")
        stored = tools.deployment_records.get(created["id"])
        assert stored["placement"] == created["placement"]

    def test_a_create_names_the_node_the_preview_showed(self, client):
        _create(client, "first")
        shown = _plan(client).json()["placement"]
        created = _create(client, "second", nodes=shown["nodes"]).json()
        assert created["nodes"] == shown["nodes"]
        assert created.get("placement") is None

    def test_two_creates_at_the_same_moment_do_not_pick_the_same_node(self, client):
        results: list = []

        def go(name):
            results.append(_create(client, name).json())

        threads = [threading.Thread(target=go, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        where = sorted(str(r.get("nodes")) for r in results)
        assert len(set(where)) == 2, results


class TestNothingFits:
    def test_it_says_each_nodes_figure_and_does_not_pick_the_control_node(
        self, client, monkeypatch
    ):
        from spark_pulse.tools import recipe_fit

        recipe_fit._cache.clear()
        monkeypatch.setattr(recipe_fit, "node_capacity", lambda *a, **k: 17 * 2**30)
        monkeypatch.setattr(recipe_fit, "_loaded_weights", lambda *a, **k: 58 * 2**30)
        monkeypatch.setattr(recipe_fit, "_stated_need", lambda recipe: None)
        before = len(tools.deploy_dispatch.list_deployments())
        response = _create(client, "big")
        assert response.status_code == 400
        text = response.json()["detail"]["message"]
        assert "spark-01" in text and "spark-02" in text
        assert len(tools.deploy_dispatch.list_deployments()) == before


class TestAMemoryTheDriverCannotUse:
    #: Zone Normal with 17.6 GB free, one block of 1 MiB and nothing larger.
    BROKEN = (
        "Node 0, zone   Normal  76914 110422 122007  85562  48876  23079  11310"
        "   4580      1      0      0      0      0      0\n"
    )

    def test_a_node_without_unbroken_blocks_is_skipped_and_the_line_says_so(
        self, client
    ):
        import dataclasses

        from spark_pulse.mock import profiles

        control = _address("spark-01")
        profiles.use(
            control, dataclasses.replace(profiles.SPARK, buddyinfo=self.BROKEN)
        )
        try:
            placement = _plan(client).json()["placement"]
        finally:
            profiles.reset()
        assert placement["labels"] == ["spark-02"]
        assert "spark-01 skipped" in placement["reason"]
        broken = {c["label"]: c["broken_memory"] for c in placement["candidates"]}
        assert broken == {"spark-01": True, "spark-02": False}
