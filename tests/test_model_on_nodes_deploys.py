"""A model held only on nodes counts for a deploy (#287)."""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app

RECIPE = "bundled/qwen2.5-0.5b-instruct"
MODEL = "nobody/node-only-model"

mock_models = importlib.import_module("spark_pulse.mock.models")


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def peers(client):
    nodes = client.get("/api/nodes").json()
    nodes = nodes.get("nodes", nodes) if isinstance(nodes, dict) else nodes
    # A peer and the control node: two nodes a run can span.
    peer = next(n["address"] for n in nodes if not n.get("is_control_plane"))
    control = next(n["address"] for n in nodes if n.get("is_control_plane"))
    return [peer, control]


@pytest.fixture(autouse=True)
def _clean():
    mock_models._node_downloads.clear()
    yield
    mock_models._node_downloads.clear()


def _hold(model, *addresses):
    mock_models._node_downloads[model] = {a: "simulated" for a in addresses}


def _plan(nodes):
    return tools.deploy_dispatch.plan_deployment(
        recipe_id=RECIPE,
        model=MODEL,
        nodes=nodes,
        params={"tensor_parallel": len(nodes)},
        allow_missing_model=True,
    )


def test_a_model_on_the_only_node_of_the_run_is_present(peers):
    _hold(MODEL, peers[0])
    assert _plan([peers[0]])["model_present"] is True


def test_a_model_on_every_node_of_the_run_is_present(peers):
    _hold(MODEL, peers[0], peers[1])
    assert _plan(peers[:2])["model_present"] is True


def test_a_model_on_some_nodes_only_is_a_finding_not_an_exception(peers):
    _hold(MODEL, peers[0])
    plan = _plan(peers[:2])
    assert plan["model_present"] is False
    text = " ".join(plan["warnings"])
    assert peers[1] in text and "download it on each node" in text


def test_the_create_refuses_a_partial_hold_naming_the_lacking_node(peers):
    _hold(MODEL, peers[0])
    with pytest.raises(tools.native_runtime.MissingModelError) as caught:
        tools.deploy_dispatch.plan_deployment(
            recipe_id=RECIPE,
            model=MODEL,
            nodes=peers[:2],
            params={"tensor_parallel": 2},
            allow_missing_model=False,
        )
    assert peers[1] in str(caught.value)


def test_a_model_nobody_holds_is_still_missing(peers):
    assert _plan([peers[0]])["model_present"] is False


def test_the_scheduled_deploy_does_not_offer_what_the_node_has(client, peers):
    _hold(MODEL, peers[0])
    response = client.post(
        "/api/scheduled-deploys",
        json={"recipe_id": RECIPE, "model": MODEL, "nodes": [peers[0]]},
    )
    assert response.status_code == 409
    assert "already here" in response.text


def test_a_partial_hold_is_still_offered_the_download_for_the_lacking(
    client, peers, monkeypatch
):
    _hold(MODEL, peers[0])
    asked = {}

    def start_downloads(model, **kwargs):
        asked.update(kwargs)
        return [{"id": "job-1", "model": model}]

    monkeypatch.setattr(tools.models, "start_downloads", start_downloads)
    response = client.post(
        "/api/scheduled-deploys",
        json={
            "recipe_id": RECIPE,
            "model": MODEL,
            "nodes": peers[:2],
            "params": {"tensor_parallel": 2},
        },
    )
    assert response.status_code == 200, response.text
    assert asked["run_nodes"] == peers[:2]


def test_the_download_is_told_the_runs_first_node(client, peers, monkeypatch):
    asked = {}

    def start_downloads(model, **kwargs):
        asked.update(kwargs)
        return [{"id": "job-1", "model": model}]

    monkeypatch.setattr(tools.models, "start_downloads", start_downloads)
    response = client.post(
        "/api/scheduled-deploys",
        json={"recipe_id": RECIPE, "model": MODEL, "nodes": [peers[1]]},
    )
    assert response.status_code == 200, response.text
    assert asked["run_nodes"] == [peers[1]]


def test_a_solo_run_downloads_where_it_lands_whatever_download_on_pins(
    client, peers, monkeypatch
):
    """A solo run names no node and lands on the control node (#392)."""
    asked = {}

    def start_downloads(model, **kwargs):
        asked.update(kwargs)
        return [{"id": "job-1", "model": model}]

    monkeypatch.setattr(tools.models, "start_downloads", start_downloads)
    response = client.post(
        "/api/scheduled-deploys", json={"recipe_id": RECIPE, "model": MODEL}
    )
    assert response.status_code == 200, response.text
    assert asked["run_nodes"] == [peers[1]]


def test_a_pinned_peer_does_not_take_a_solo_runs_download():
    from spark_pulse.tools import download_target

    class _Probes:
        def control_has_agent(self):
            return True

        def control_has_room(self, needed):
            return True

        def node_free_bytes(self, record):
            return 10**12

        def node_reach(self, record):
            return "reachable"

    records = tools.node_registry.list_nodes()
    control = next(n for n in records if n.is_control_plane)
    other = next(n for n in records if not n.is_control_plane)
    targets = download_target.resolve_run(
        mode=f"node:{other.id}",
        needed_bytes=1,
        run_nodes=[control.address],
        probes=_Probes(),
    )
    assert [t.kind for t in targets] == [download_target.KIND_CONTROL]


# ── A repository the recipe's ``downloads`` names is held to the same rule ──

EXTRA = "nobody/node-only-extra"


@pytest.fixture
def names_another_repository(monkeypatch):
    get_recipe = tools.recipes.get_recipe

    def with_downloads(recipe_id):
        recipe = get_recipe(recipe_id)
        if recipe is not None and recipe_id == RECIPE:
            recipe = {**recipe, "downloads": [{"repo": EXTRA}]}
        return recipe

    monkeypatch.setattr(tools.recipes, "get_recipe", with_downloads)


def _plan_with_extra(nodes, allow_missing_model=True):
    return tools.deploy_dispatch.plan_deployment(
        recipe_id=RECIPE,
        nodes=nodes,
        params={"tensor_parallel": len(nodes)},
        allow_missing_model=allow_missing_model,
    )


@pytest.mark.usefixtures("names_another_repository")
def test_a_named_repository_on_every_node_of_the_run_is_present(peers):
    _hold(EXTRA, peers[0], peers[1])
    plan = _plan_with_extra(peers[:2], allow_missing_model=False)
    assert plan["downloads"] == [
        {"repo": EXTRA, "patterns": [], "present": True, "lacking": []}
    ]


@pytest.mark.usefixtures("names_another_repository")
def test_a_named_repository_on_some_nodes_only_names_the_lacking(peers):
    _hold(EXTRA, peers[0])
    plan = _plan_with_extra(peers[:2])
    assert plan["model_present"] is True
    assert plan["downloads"] == [
        {"repo": EXTRA, "patterns": [], "present": False, "lacking": [peers[1]]}
    ]
    with pytest.raises(tools.native_runtime.MissingModelError) as caught:
        _plan_with_extra(peers[:2], allow_missing_model=False)
    assert caught.value.model == EXTRA
    assert f"repository '{EXTRA}'" in str(caught.value)
    assert peers[1] in str(caught.value)
