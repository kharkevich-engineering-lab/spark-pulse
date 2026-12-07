"""`control_plane.agent: off` — a control plane with no agent of its own (#279)."""

from __future__ import annotations

import os
import sys

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import spark_pulse.tools.cache  # noqa: F401 — the real submodule
import spark_pulse.tools.node_registry  # noqa: F401 — the real submodule
from spark_pulse import cli
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.mock import node_registry as mock_registry
from spark_pulse.tools import node_stats, recipe_fit


real_registry = sys.modules["spark_pulse.tools.node_registry"]
cache = sys.modules["spark_pulse.tools.cache"]


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("SPARK_PULSE_CONTROL_AGENT", raising=False)
    mock_registry.reset()
    yield
    monkeypatch.delenv("SPARK_PULSE_CONTROL_AGENT", raising=False)
    mock_registry.reset()


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
    mock_registry.reset()


@pytest.fixture
def off_client(off):
    with TestClient(create_app()) as client:
        yield client


def _recipe(client) -> str:
    return next(
        r["id"]
        for r in client.get("/api/recipes").json()
        if r.get("engine") == "vllm" and not r.get("cluster_only")
    )


class TestTheSetting:
    def test_auto_is_the_default(self):
        assert config.control_agent == "auto"
        assert config.control_agent_enabled is True

    @pytest.mark.parametrize("value", ["off", "OFF", "false", "0"])
    def test_the_env_var_turns_it_off(self, monkeypatch, value):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", value)
        assert config.control_agent == "off"
        assert config.control_agent_enabled is False

    def test_anything_else_reads_as_auto(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "banana")
        assert config.control_agent == "auto"

    def test_settings_json_is_read_when_the_env_is_unset(self, monkeypatch):
        monkeypatch.setitem(config._data, "control_plane", {"agent": "off"})
        assert config.control_agent == "off"

    def test_the_flag_is_the_same_as_off(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        result = CliRunner().invoke(cli.main, ["start", "--control-only", "--dry-run"])
        assert result.exit_code == 0
        assert os.environ["SPARK_PULSE_CONTROL_AGENT"] == "off"

    def test_it_is_reported_and_not_editable(self, off_client):
        body = off_client.get("/api/settings").json()
        assert body["environment"]["control_agent"] == "off"
        rejected = off_client.put("/api/settings", json={"control_agent": "auto"})
        assert rejected.status_code == 400


class TestOff:
    def test_the_app_boots_with_no_control_row(self, off_client):
        assert off_client.get("/health").status_code == 200
        nodes = off_client.get("/api/nodes").json()
        assert nodes and not any(n["is_control_plane"] for n in nodes)

    def test_auto_keeps_the_control_row(self):
        with TestClient(create_app()) as client:
            assert any(n["is_control_plane"] for n in client.get("/api/nodes").json())

    def test_a_production_start_asks_for_no_local_agent(self, off, monkeypatch):
        monkeypatch.setattr("spark_pulse.app.is_simulation", lambda: False)
        calls: dict = {}
        real = agent_runtime.start_runtime

        async def spy(**kwargs):
            calls.update(kwargs)
            return await real(**kwargs)

        monkeypatch.setattr(agent_runtime, "start_runtime", spy)
        with TestClient(create_app()):
            pass
        assert calls["local_agent"] is False

    def test_auto_in_production_asks_for_one(self, monkeypatch):
        monkeypatch.setattr("spark_pulse.app.is_simulation", lambda: False)
        calls: dict = {}

        async def stop_here(**kwargs):
            calls.update(kwargs)
            raise RuntimeError("stop")

        monkeypatch.setattr(agent_runtime, "start_runtime", stop_here)
        with pytest.raises(RuntimeError):
            with TestClient(create_app()):
                pass
        assert calls["local_agent"] is True

    def test_register_self_is_never_called(self, off, monkeypatch):
        from spark_pulse import tools

        called = []
        monkeypatch.setattr(
            tools.node_registry, "register_self", lambda **k: called.append(1)
        )
        with TestClient(create_app()):
            pass
        assert called == []

    def test_a_stale_control_row_is_left_and_never_schedulable(self, off):
        node = real_registry.add_node(name="old", is_control_plane=True)
        assert node.id not in {n.id for n in real_registry.schedulable_nodes()}
        assert real_registry.get_node(node.id) is not None

    def test_the_cluster_block_does_not_count_this_machine(self, off_client):
        body = off_client.get("/api/settings").json()
        assert body["cluster"]["node_count"] == len(off_client.get("/api/nodes").json())

    def test_the_fleet_is_the_peers_alone(self, off):
        assert "control" not in {n.id for n in recipe_fit.fleet() or []}

    def test_memory_asks_the_peers_and_not_this_machine(self, off_client):
        nodes = off_client.get("/api/memory").json()["nodes"]
        assert nodes
        assert not any(n["is_control_plane"] for n in nodes)

    def test_memory_with_an_empty_registry_is_empty(self, off, monkeypatch):
        monkeypatch.setattr(node_stats, "_registry_nodes", lambda: [])
        assert node_stats.collect() == {"nodes": []}

    def test_cache_with_an_empty_registry_is_empty(self, off, monkeypatch):
        monkeypatch.setattr(cache, "_registry_nodes", lambda: [])
        assert cache.get_cache_status() == {"nodes": []}

    def test_a_stale_control_row_is_shown_not_asked(self, off, monkeypatch):
        real_registry.add_node(name="old", is_control_plane=True)
        record = real_registry.self_node()
        monkeypatch.setattr(node_stats, "_registry_nodes", lambda: [record])
        monkeypatch.setattr(cache, "_registry_nodes", lambda: [record])
        block = node_stats.collect()["nodes"][0]
        assert block["reachable"] is False and "no agent" in block["error"]
        block = cache.get_cache_status()["nodes"][0]
        assert block["reachable"] is False and "no agent" in block["reason"]

    def test_a_deploy_plan_lands_on_a_peer(self, off_client):
        plan = off_client.post(
            "/api/deployments/plan", json={"recipe_id": _recipe(off_client)}
        )
        assert plan.status_code == 200, plan.text
        addresses = {n["address"] for n in off_client.get("/api/nodes").json()}
        assert set(plan.json()["nodes"]) <= addresses

    def test_the_doctor_reads_a_peer(self, off_client):
        peer = off_client.get("/api/nodes").json()[0]["id"]
        assert off_client.get(f"/api/nodes/{peer}/doctor").status_code == 200

    def test_the_control_only_fleet_loses_its_control_row_too(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "control-only")
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        mock_registry.reset()
        assert {n.name for n in mock_registry.list_nodes()} == {"spark-02", "spark-03"}
