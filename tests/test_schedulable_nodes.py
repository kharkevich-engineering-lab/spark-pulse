"""Schedulable nodes: a control-only machine is never given an engine (#277)."""

from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

import spark_pulse.tools  # noqa: F401 — ensures the package is loaded
import spark_pulse.tools.node_registry  # noqa: F401 — the real submodule
from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry
from spark_pulse.tools import recipe_fit
from spark_pulse.tools.recipe_fit import WONT_RUN

real_registry = sys.modules["spark_pulse.tools.node_registry"]

CONTROL = "192.168.1.100"
PEER_A = "10.0.0.11"
PEER_B = "10.0.0.12"


@pytest.fixture(autouse=True)
def clean_registry():
    mock_registry.reset()
    yield
    mock_registry.reset()


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def control_only(monkeypatch):
    """A control row marked unschedulable beside two GPU peers."""
    monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "control-only")
    mock_registry.reset()


def _recipe_id(client) -> str:
    return next(
        r["id"]
        for r in client.get("/api/recipes").json()
        if r.get("engine") == "vllm" and not r.get("cluster_only")
    )


def _plan(client, **body):
    return client.post(
        "/api/deployments/plan", json={"recipe_id": _recipe_id(client), **body}
    )


class TestTheRecord:
    def test_a_record_without_the_key_reads_true(self):
        assert real_registry.NodeRecord.from_dict({"id": "x"}).schedulable is True

    def test_the_field_round_trips(self):
        node = real_registry.NodeRecord(id="x", schedulable=False)
        assert real_registry.NodeRecord.from_dict(node.to_dict()).schedulable is False

    def test_the_real_registry_persists_it(self):
        node = real_registry.add_node(name="p", address="10.9.9.9")
        assert node.schedulable is True
        real_registry.update_node(node.id, schedulable=False)
        assert real_registry.get_node(node.id).schedulable is False
        assert node.id not in {n.id for n in real_registry.schedulable_nodes()}

    def test_a_dead_node_is_not_schedulable_either(self):
        node = real_registry.add_node(name="p", address="10.9.9.9")
        real_registry.update_node(node.id, state="dead")
        assert node.id not in {n.id for n in real_registry.schedulable_nodes()}

    def test_a_non_boolean_is_refused(self):
        node = real_registry.add_node(name="p", address="10.9.9.9")
        with pytest.raises(ValueError, match="schedulable"):
            real_registry.update_node(node.id, schedulable="false")


class TestThePatch:
    def test_accepts_a_boolean(self, client):
        node = client.get("/api/nodes").json()[1]
        updated = client.patch(f"/api/nodes/{node['id']}", json={"schedulable": False})
        assert updated.status_code == 200
        assert updated.json()["schedulable"] is False

    @pytest.mark.parametrize("value", ["false", 0, None])
    def test_rejects_a_non_boolean(self, client, value):
        node = client.get("/api/nodes").json()[1]
        response = client.patch(f"/api/nodes/{node['id']}", json={"schedulable": value})
        assert response.status_code == 400
        assert "schedulable" in response.json()["detail"]

    def test_the_mock_twin_has_the_helper(self):
        assert {n.id for n in mock_registry.schedulable_nodes()} == {
            n.id for n in mock_registry.list_nodes()
        }


class TestTheDefaultsAreUnchanged:
    def test_an_unnamed_deploy_still_lands_on_the_control_node(self, client):
        response = _plan(client)
        assert response.status_code == 200, response.text
        assert response.json()["nodes"] == []


class TestThePlannerMatrix:
    def test_two_free_peers_choose_deterministically(self, client, control_only):
        first = _plan(client)
        assert first.status_code == 200, first.text
        body = first.json()
        assert len(body["nodes"]) == 1 and body["nodes"][0] in (PEER_A, PEER_B)
        assert any("not schedulable" in w for w in body["warnings"])
        assert _plan(client).json()["nodes"] == body["nodes"]

    def test_an_occupied_peer_is_passed_over(self, client, control_only, monkeypatch):
        from spark_pulse.tools import placement

        for busy, free in ((PEER_A, PEER_B), (PEER_B, PEER_A)):
            monkeypatch.setattr(
                placement, "occupied_by_others", lambda busy=busy: {busy}
            )
            body = _plan(client).json()
            assert body["nodes"] == [free]
            assert any("no run of ours occupies" in w for w in body["warnings"])
            assert body["nodes"] == [free]

    def test_the_choice_is_the_lowest_id_and_asks_no_node(
        self, client, control_only, monkeypatch
    ):
        from spark_pulse import tools as t

        def boom(*_a, **_k):
            raise AssertionError("a node was asked")

        monkeypatch.setattr(t.node_stats, "node_memory", boom)
        lowest = min(
            (n for n in mock_registry.list_nodes() if n.schedulable),
            key=lambda n: n.id,
        )
        assert _plan(client).json()["nodes"] == [lowest.address]

    def test_an_unreadable_registry_with_no_node_named_is_refused(
        self, client, control_only, monkeypatch
    ):
        def broken():
            raise RuntimeError("registry down")

        monkeypatch.setattr(tools.node_registry, "list_nodes", broken)
        response = _plan(client)
        assert response.status_code == 400
        assert "could not be read" in response.text

    def test_an_alias_of_the_control_machine_is_refused(
        self, client, control_only, monkeypatch
    ):
        monkeypatch.setattr(
            tools.node_service, "is_local_address", lambda a: a == "control.local"
        )
        response = _plan(client, nodes=["control.local"])
        assert response.status_code == 400
        assert "not schedulable" in response.text

    def test_a_named_unschedulable_node_among_several_is_still_refused(
        self, client, control_only
    ):
        response = _plan(client, nodes=[PEER_A, CONTROL])
        assert response.status_code == 400
        assert "not schedulable" in response.text

    def test_one_schedulable_node_is_chosen_and_said(self, client, control_only):
        peer = next(n for n in mock_registry.list_nodes() if n.address == PEER_B)
        mock_registry.update_node(peer.id, schedulable=False)
        response = _plan(client)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["nodes"] == [PEER_A]
        assert any("only schedulable node" in w for w in body["warnings"])

    def test_no_schedulable_node_is_refused(self, client, control_only):
        for node in mock_registry.list_nodes():
            mock_registry.update_node(node.id, schedulable=False)
        response = _plan(client)
        assert response.status_code == 400
        assert "no schedulable node" in response.text

    def test_naming_the_control_node_is_refused_with_the_reason(
        self, client, control_only
    ):
        response = _plan(client, nodes=[CONTROL])
        assert response.status_code == 400
        assert "not schedulable" in response.text

    def test_naming_a_schedulable_peer_works(self, client, control_only):
        response = _plan(client, nodes=[PEER_A])
        assert response.status_code == 200, response.text
        assert response.json()["nodes"] == [PEER_A]

    def test_schedulable_never_enters_the_intent_hash(self, client):
        peer = next(n for n in mock_registry.list_nodes() if n.address == PEER_A)
        before = _plan(client, nodes=[PEER_A]).json()["intent_hash"]
        mock_registry.update_node(peer.id, schedulable=True)
        after = _plan(client, nodes=[PEER_A]).json()["intent_hash"]
        assert before == after


class TestTheFit:
    def test_the_fleet_leaves_out_an_unschedulable_control_node(self, control_only):
        names = {n.name for n in recipe_fit.fleet()}
        assert names == {"spark-02", "spark-03"}

    def test_a_recipe_with_no_schedulable_node_wont_run(self, control_only):
        for node in mock_registry.list_nodes():
            mock_registry.update_node(node.id, schedulable=False)
        assert recipe_fit.fleet() == []
        found = recipe_fit.fit({"engine_support": []}, [], [])
        assert (found.verdict, found.reason) == (WONT_RUN, "no schedulable node")

    def test_an_unreadable_registry_is_unknown_not_wont_run(self, monkeypatch):
        def broken():
            raise RuntimeError("registry down")

        monkeypatch.setattr(tools.node_registry, "list_nodes", broken)
        fits = recipe_fit.annotate([{"id": "r", "engine_support": []}])
        assert fits[0]["fit"]["verdict"] == "unknown"

    def test_an_empty_name_list_with_an_unschedulable_control_is_not_skipped(
        self, control_only
    ):
        assert {n.name for n in recipe_fit.platforms_of([])} == {"spark-02", "spark-03"}

    def test_a_persisted_non_boolean_reads_true(self):
        assert real_registry.NodeRecord.from_dict({"schedulable": "no"}).schedulable

    def test_the_synthetic_this_machine_is_kept_only_without_a_control_row(
        self, monkeypatch
    ):
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [])
        monkeypatch.setattr(tools.node_registry, "schedulable_nodes", lambda: [])
        assert [n.name for n in recipe_fit.fleet()] == ["this machine"]


class TestTheClusterBlock:
    def test_an_unschedulable_control_node_is_not_counted(
        self, client, control_only, monkeypatch
    ):
        from spark_pulse.config import config

        monkeypatch.setitem(config._data, "cluster_enabled", False)
        block = client.get("/api/settings").json()["cluster"]
        assert block == {"available": True, "node_count": 2, "forced": False}

    def test_one_schedulable_peer_beside_an_unschedulable_control_is_no_cluster(
        self, client, control_only, monkeypatch
    ):
        from spark_pulse.config import config

        monkeypatch.setitem(config._data, "cluster_enabled", False)
        peer = next(n for n in mock_registry.list_nodes() if n.address == PEER_B)
        mock_registry.update_node(peer.id, schedulable=False)
        block = client.get("/api/settings").json()["cluster"]
        assert block == {"available": False, "node_count": 1, "forced": False}

    def test_an_unschedulable_peer_is_not_a_cluster(self, client, monkeypatch):
        from spark_pulse.config import config

        monkeypatch.setitem(config._data, "cluster_enabled", False)
        peer = next(n for n in mock_registry.list_nodes() if n.address == PEER_A)
        mock_registry.update_node(peer.id, schedulable=False)
        block = client.get("/api/settings").json()["cluster"]
        assert block == {"available": False, "node_count": 1, "forced": False}
