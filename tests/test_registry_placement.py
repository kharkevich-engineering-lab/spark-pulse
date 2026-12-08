"""Where the image registry runs: off, on the control node, or on a node (#288).

The real module over its seams, as ``test_tools_registry.py`` does. A node-hosted
registry is driven through :class:`registry.AgentRunner`, which these tests give
a fake node service: nothing here runs a process or opens a socket.
"""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

registry = importlib.import_module("spark_pulse.tools.registry")

from spark_pulse import config as config_module  # noqa: E402
from spark_pulse import tools  # noqa: E402
from spark_pulse.app import create_app  # noqa: E402
from spark_pulse.config import config  # noqa: E402
from spark_pulse.mock.registry import SimulatedRegistry  # noqa: E402

REF = "ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/vllm:0.1.0"
DIGEST = "sha256:" + "a1" * 32
NODE = SimpleNamespace(id="node-b", address="10.0.0.2", is_control_plane=False)
CONTROL = SimpleNamespace(id="ctl", address="10.0.0.1", is_control_plane=True)


@pytest.fixture(autouse=True)
def private_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(config_module, "_SECRETS_PATH", tmp_path / "secrets.json")
    monkeypatch.setattr(type(config), "get_secret", lambda self, key: "")
    snapshot = dict(config._data)
    yield
    config._data.clear()
    config._data.update(snapshot)


@pytest.fixture
def nodes(monkeypatch):
    table = {NODE.id: NODE, CONTROL.id: CONTROL}
    monkeypatch.setattr(registry, "_host_node", lambda host: table.get(host))
    return table


def _host(value):
    config._data["image_registry"] = {"host": value} if value else {}


class FakeService:
    """The few container operations the registry drives on a node."""

    def __init__(self, sim: SimulatedRegistry | None = None):
        self.sim = sim or SimulatedRegistry()
        self.runs: list[dict] = []
        self.removed: list[str] = []
        self.containers: dict[str, str] = {}

    def run_container(self, image, name, env, metadata, **kwargs):
        self.runs.append({"image": image, "name": name, "env": env, **kwargs})
        self.containers[name] = "running"
        if image == registry.SKOPEO_IMAGE:
            self.sim._skopeo(["skopeo", *kwargs["command"]])
            self.containers[name] = "exited"
        return SimpleNamespace(id="x", name=name)

    def get_container_status(self, name):
        state = self.containers.get(name, "missing")
        return {
            "status": state,
            "running": state == "running",
            "state": {"ExitCode": 0},
            "error": None,
        }

    def stop_container(self, name, timeout=30):
        self.removed.append(name)
        return self.containers.pop(name, None) is not None

    def get_logs(self, name, tail=200):
        return "Copying image\n"


# ── Which host ───────────────────────────────────────────────────────────────


class TestTheHost:
    def test_the_default_is_the_control_node(self, nodes):
        assert registry.resolve_host() == "control"

    def test_control_only_defaults_to_off(self, nodes, monkeypatch):
        monkeypatch.setattr(type(config), "control_agent_enabled", False)
        assert registry.resolve_host() == "off"

    def test_ha_defaults_to_off_and_accepts_control_with_a_warning(
        self, nodes, monkeypatch
    ):
        from spark_pulse import cluster

        monkeypatch.setattr(cluster, "ha_mode", lambda: True)
        assert registry.resolve_host() == "off"
        _host("control")
        assert registry.resolve_host() == "control"
        assert "failover" in registry.host_warning()

    def test_a_named_node_is_kept_and_the_control_nodes_id_is_control(self, nodes):
        _host("node-b")
        assert registry.resolve_host() == "node-b"
        _host("ctl")
        assert registry.resolve_host() == "control"

    def test_off_keeps_no_registry(self, nodes):
        _host("off")
        assert registry.unavailable_reason() == registry.OFF_REASON
        status = registry.status(registry.load_settings())
        assert status["available"] is False and status["reason_code"] == "off"

    def test_a_node_is_available_even_without_a_control_agent(self, nodes, monkeypatch):
        monkeypatch.setattr(type(config), "control_agent_enabled", False)
        _host("node-b")
        assert registry.unavailable_reason() == ""

    def test_an_unknown_node_is_unavailable_with_the_reason(self, nodes):
        _host("ghost")
        assert "not a registered node" in registry.unavailable_reason()
        assert registry.host_problem("ghost")

    def test_seeding_with_no_registry_is_refused(self, nodes):
        _host("off")
        with pytest.raises(registry.SeedError):
            registry.seed(REF, DIGEST)


# ── A registry on a node ─────────────────────────────────────────────────────


class TestOnANode:
    @pytest.fixture
    def settings(self, nodes):
        _host("node-b")
        return registry.load_settings()

    def test_it_binds_the_nodes_address_and_keeps_its_data_in_a_volume(self, settings):
        assert settings.on_node and settings.address == "10.0.0.2"
        assert settings.data_dir == registry.NODE_DATA_VOLUME
        assert settings.publish_binds == ["10.0.0.2:5000:5000"]

    def test_every_node_still_names_its_copy_by_loopback(self, settings):
        ref = f"ghcr.io/org/vllm@{DIGEST}"
        assert (
            registry.loopback_reference(ref, settings=settings)
            == f"127.0.0.1:5000/org/vllm@{DIGEST}"
        )

    def test_the_relay_target_is_that_nodes_address_for_every_node(self, settings):
        assert registry.relay_target(settings) == "10.0.0.2:5000"

    def test_starting_it_runs_the_registry_on_host_networking_through_the_agent(
        self, settings
    ):
        service = FakeService()
        runner = registry.AgentRunner(settings, service, lambda a, p: True)

        state = registry.start(settings, runner)

        run = service.runs[0]
        assert run["image"] == registry.REGISTRY_IMAGE
        assert run["network_host"] is True and run["auto_remove"] is False
        assert run["env"]["REGISTRY_HTTP_ADDR"] == "10.0.0.2:5000"
        assert run["mounts"] == {registry.NODE_DATA_VOLUME: "/var/lib/registry"}
        assert state["running"] is True and state["host"] == "node-b"

    def test_a_registry_that_does_not_answer_is_not_serving(self, settings):
        service = FakeService()
        runner = registry.AgentRunner(settings, service, lambda a, p: False)
        service.containers[settings.container_name] = "running"

        assert registry.status(settings, runner)["running"] is False

    def test_a_stopped_one_is_replaced_not_started(self, settings):
        service = FakeService()
        service.containers[settings.container_name] = "exited"
        up = {"v": False}

        def answers(address, port):
            return up["v"]

        runner = registry.AgentRunner(settings, service, answers)
        up["v"] = True
        registry.start(settings, runner)

        assert settings.container_name in service.removed
        assert service.runs and service.runs[0]["image"] == registry.REGISTRY_IMAGE

    def test_stopping_it_removes_the_container(self, settings):
        service = FakeService()
        service.containers[settings.container_name] = "running"
        runner = registry.AgentRunner(settings, service, lambda a, p: True)

        registry.stop(settings, runner)

        assert service.removed == [settings.container_name]

    def test_seeding_runs_skopeo_as_a_container_on_the_node(self, settings):
        sim = SimulatedRegistry()
        service = FakeService(sim)
        runner = registry.AgentRunner(settings, service, lambda a, p: True)

        seeded = registry.seed(
            REF, DIGEST, settings=settings, runner=runner, http=sim.head
        )

        copy = next(r for r in service.runs if r["image"] == registry.SKOPEO_IMAGE)
        assert copy["network_host"] is True and copy["entrypoint_clear"] is False
        assert copy["command"][0] == "copy" and "--preserve-digests" in copy["command"]
        # Pushed to the node's own address, from the node, over plain HTTP.
        assert any(
            c.startswith("docker://10.0.0.2:5000/") for c in copy["command"]
        ) and ("--dest-tls-verify=false" in copy["command"])
        assert seeded["tool"] == "skopeo-container" and seeded["verified"] is True
        assert seeded["registry_base"] == "10.0.0.2:5000"
        # The copy's own container is cleaned up.
        assert copy["name"] in service.removed

    def test_the_upstream_credential_is_never_sent_to_a_node(
        self, settings, monkeypatch
    ):
        monkeypatch.setattr(registry, "upstream_credentials", lambda: ("u", "p"))
        sim = SimulatedRegistry()
        service = FakeService(sim)
        runner = registry.AgentRunner(settings, service, lambda a, p: True)

        with pytest.raises(registry.SeedError):
            registry.seed(REF, DIGEST, settings=settings, runner=runner, http=sim.head)

        assert not [r for r in service.runs if r["image"] == registry.SKOPEO_IMAGE]


class TestTheColocatedDefaultIsUnchanged:
    def test_control_binds_loopback_and_lan_and_pushes_to_loopback(self, nodes):
        settings = registry.load_settings({"address": "10.0.0.1"})
        assert not settings.on_node
        assert settings.publish_binds == ["10.0.0.1:5000:5000", "127.0.0.1:5000:5000"]
        assert settings.push_base == "127.0.0.1:5000"
        assert registry.relay_target(settings) == "10.0.0.1:5000"


# ── The settings route ───────────────────────────────────────────────────────


@pytest.fixture
def client():
    with TestClient(create_app()) as test_client:
        yield test_client


class TestTheSetting:
    def test_host_is_the_only_editable_registry_key(self, client):
        response = client.put("/api/settings", json={"image_registry": {"port": 1}})
        assert response.status_code == 400
        assert "port" in response.json()["detail"]

    def test_off_and_control_are_accepted_and_reported(self, client):
        response = client.put("/api/settings", json={"image_registry": {"host": "off"}})
        assert response.status_code == 200
        body = response.json()
        assert body["image_registry"] == {"host": "off"}
        assert body["environment"]["image_registry"]["available"] is False
        assert body["environment"]["image_registry"]["reason"] == "off"
        assert body["environment"]["image_registry"]["host"] == "off"

    def test_a_registered_node_is_accepted(self, client):
        node = tools.node_registry.add_node(name="b", address="10.9.9.2")
        response = client.put(
            "/api/settings", json={"image_registry": {"host": node.id}}
        )
        assert response.status_code == 200
        assert response.json()["image_registry"]["host"] == node.id

    def test_an_unregistered_node_is_refused(self, client):
        response = client.put(
            "/api/settings", json={"image_registry": {"host": "ghost"}}
        )
        assert response.status_code == 400
        assert "not a registered node" in response.json()["detail"]

    def test_an_empty_host_clears_it_back_to_the_default(self, client):
        client.put("/api/settings", json={"image_registry": {"host": "off"}})
        response = client.put("/api/settings", json={"image_registry": {"host": ""}})
        assert response.status_code == 200
        assert response.json()["image_registry"]["host"] == ""

    def test_saving_keeps_the_registrys_other_settings(self, client):
        config._data["image_registry"] = {"mode": "proxy", "port": 5001}
        client.put("/api/settings", json={"image_registry": {"host": "off"}})
        assert config.image_registry["port"] == 5001
        assert config.image_registry["mode"] == "proxy"


class TestThePullPath:
    REF_DIGEST = f"ghcr.io/org/vllm@{DIGEST}"

    def _stub(self, monkeypatch, host):
        from spark_pulse.tools.backends.docker import images, state

        monkeypatch.setattr(tools.registry, "node_reference", lambda ref: "x/" + ref)
        monkeypatch.setattr(state, "_rank_is_here", lambda entry: True)
        _host(host)
        return images

    def test_with_the_registry_on_the_control_node_it_pulls_without_a_relay(
        self, nodes, monkeypatch
    ):
        images = self._stub(monkeypatch, "control")
        name, relay = images._relayed_source("10.0.0.1", self.REF_DIGEST)
        assert name.startswith("127.0.0.1:5000/") and relay is None

    def test_with_it_on_a_node_even_the_control_node_pulls_through_a_relay(
        self, nodes, monkeypatch
    ):
        images = self._stub(monkeypatch, "node-b")
        name, relay = images._relayed_source("10.0.0.1", self.REF_DIGEST)
        assert name.startswith("127.0.0.1:5000/") and relay == "10.0.0.2:5000"

    def test_with_no_registry_every_node_pulls_upstream(self, nodes, monkeypatch):
        images = self._stub(monkeypatch, "off")
        assert images._relayed_source("10.0.0.2", self.REF_DIGEST) is None


class TestThePreflight:
    def test_a_node_that_cannot_reach_upstream_is_named_when_none_is_kept(
        self, nodes, monkeypatch
    ):
        preflight = importlib.import_module("spark_pulse.tools.preflight")

        _host("off")
        reach = {"registries": [{"host": "ghcr.io", "state": "unreachable"}]}
        monkeypatch.setattr(tools.outbound, "reach_payload", lambda *a, **k: reach)
        monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
        monkeypatch.setattr(tools.node_facts, "facts_age", lambda node_id: 0.0)

        assert (
            preflight._upstream_unreachable(SimpleNamespace(id="node-b")) == "ghcr.io"
        )

    def test_with_a_registry_kept_nothing_is_said_about_upstream(
        self, nodes, monkeypatch
    ):
        preflight = importlib.import_module("spark_pulse.tools.preflight")

        _host("control")
        assert preflight._upstream_unreachable(SimpleNamespace(id="node-b")) == ""
