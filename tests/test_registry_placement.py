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
IMAGE = "ghcr.io/org/vllm@" + DIGEST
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
        #: What a finished container reports; None leaves ExitCode out.
        self.exit_code: int | None = 0
        #: Overrides the status a container reports (e.g. "missing", "running").
        self.force_status: str | None = None

    def run_container(self, image, name, env, metadata, **kwargs):
        self.runs.append({"image": image, "name": name, "env": env, **kwargs})
        self.containers[name] = "running"
        if image == registry.SKOPEO_IMAGE:
            if not self.exit_code:
                self.sim._skopeo(["skopeo", *kwargs["command"]])
            self.containers[name] = "exited"
        return SimpleNamespace(id="x", name=name)

    def get_container_status(self, name):
        state = self.force_status or self.containers.get(name, "missing")
        exit_state = {} if self.exit_code is None else {"ExitCode": self.exit_code}
        return {
            "status": state,
            "running": state == "running",
            "state": exit_state,
            "error": None,
        }

    def stop_container(self, name, timeout=30):
        self.removed.append(name)
        return self.containers.pop(name, None) is not None

    def get_logs(self, name, tail=200):
        return (
            "Copying image\nfatal: it broke\n" if self.exit_code else "Copying image\n"
        )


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

        monkeypatch.setattr(cluster, "ha_configured", lambda: True)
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
        runner = registry.AgentRunner(settings, service)

        state = registry.start(settings, runner)

        run = service.runs[0]
        assert run["image"] == registry.REGISTRY_IMAGE
        assert run["network_host"] is True and run["auto_remove"] is False
        assert run["env"]["REGISTRY_HTTP_ADDR"] == "10.0.0.2:5000"
        assert run["mounts"] == {registry.NODE_DATA_VOLUME: "/var/lib/registry"}
        assert state["running"] is True and state["host"] == "node-b"

    def test_a_running_container_is_serving_whatever_a_connect_from_here_says(
        self, settings, monkeypatch
    ):
        """The node's agent decides: a failed probe from the control plane is
        no reason to recreate a container the node reports up."""
        service = FakeService()
        service.containers[settings.container_name] = "running"
        runner = registry.AgentRunner(settings, service)
        monkeypatch.setattr(registry, "_answers", lambda s: False)

        assert registry.status(settings, runner)["running"] is True
        registry.start(settings, runner)
        assert service.runs == [] and service.removed == []

    def test_a_stopped_one_is_replaced_not_started(self, settings):
        service = FakeService()
        service.containers[settings.container_name] = "exited"
        runner = registry.AgentRunner(settings, service)

        registry.start(settings, runner)

        assert settings.container_name in service.removed
        assert service.runs and service.runs[0]["image"] == registry.REGISTRY_IMAGE

    def test_stopping_it_removes_the_container(self, settings):
        service = FakeService()
        service.containers[settings.container_name] = "running"
        runner = registry.AgentRunner(settings, service)

        registry.stop(settings, runner)

        assert service.removed == [settings.container_name]

    def test_seeding_runs_skopeo_as_a_container_on_the_node(self, settings):
        sim = SimulatedRegistry()
        service = FakeService(sim)
        runner = registry.AgentRunner(settings, service)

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

    def test_a_stored_credential_never_reaches_a_node_and_public_images_still_seed(
        self, settings, monkeypatch
    ):
        monkeypatch.setattr(registry, "upstream_credentials", lambda: ("u", "p"))
        sim = SimulatedRegistry()
        service = FakeService(sim)
        runner = registry.AgentRunner(settings, service)

        seeded = registry.seed(
            REF, DIGEST, settings=settings, runner=runner, http=sim.head
        )

        assert seeded["verified"] is True
        copy = next(r for r in service.runs if r["image"] == registry.SKOPEO_IMAGE)
        assert "--src-creds" not in copy["command"] and "u:p" not in copy["command"]

    def test_a_private_image_fails_with_the_reason_the_credential_was_withheld(
        self, settings, monkeypatch
    ):
        monkeypatch.setattr(registry, "upstream_credentials", lambda: ("u", "p"))
        service = FakeService()
        service.exit_code = 1
        runner = registry.AgentRunner(settings, service)

        with pytest.raises(registry.SeedError) as raised:
            registry.seed(REF, DIGEST, settings=settings, runner=runner)

        assert "stays on the control plane" in str(raised.value) or "fatal" in str(
            raised.value
        )
        result = runner(
            [
                "docker",
                "run",
                "--rm",
                registry.SKOPEO_IMAGE,
                "copy",
                "--src-creds",
                "u:p",
            ],
            5,
        )
        assert result.returncode == 1 and "stays on the control plane" in result.message

    def test_a_skopeo_container_with_no_exit_code_is_an_error(self, settings):
        service = FakeService()
        service.exit_code = None
        runner = registry.AgentRunner(settings, service)

        result = runner(["docker", "run", registry.SKOPEO_IMAGE, "copy"], 5)

        assert result.returncode == 1 and "without an exit code" in result.message

    def test_a_skopeo_container_that_vanished_is_an_error(self, settings):
        service = FakeService()
        service.force_status = "missing"
        runner = registry.AgentRunner(settings, service)

        result = runner(["docker", "run", registry.SKOPEO_IMAGE, "copy"], 5)

        assert result.returncode == 1 and "missing" in result.message

    def test_a_timeout_carries_the_log_tail(self, settings, monkeypatch):
        import time as time_module

        service = FakeService()
        service.force_status = "running"
        runner = registry.AgentRunner(settings, service)
        monkeypatch.setattr(time_module, "sleep", lambda s: None)
        ticks = iter([0, 0, 100, 100, 100])
        monkeypatch.setattr(time_module, "monotonic", lambda: next(ticks, 1000))

        result = runner(["docker", "run", registry.SKOPEO_IMAGE, "copy"], 10)

        assert result.returncode == 124
        assert "did not finish" in result.message and "Copying image" in result.message

    def test_the_address_override_is_ignored_for_a_node_host(self, nodes):
        _host("node-b")
        config._data["image_registry"] = {"host": "node-b", "address": "192.168.9.9"}

        settings = registry.load_settings()

        assert settings.address == "10.0.0.2"
        assert settings.publish_binds == ["10.0.0.2:5000:5000"]
        assert registry.relay_target(settings) == "10.0.0.2:5000"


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
            preflight._upstream_unreachable(SimpleNamespace(id="node-b"), IMAGE)
            == "ghcr.io"
        )

    def test_with_a_registry_kept_nothing_is_said_about_upstream(
        self, nodes, monkeypatch
    ):
        preflight = importlib.import_module("spark_pulse.tools.preflight")

        _host("control")
        assert (
            preflight._upstream_unreachable(SimpleNamespace(id="node-b"), IMAGE) == ""
        )

    def test_another_registry_being_unreachable_does_not_block_this_image(
        self, nodes, monkeypatch
    ):
        preflight = importlib.import_module("spark_pulse.tools.preflight")
        _host("off")
        reach = {"registries": [{"host": "docker.io", "state": "unreachable"}]}
        monkeypatch.setattr(tools.outbound, "reach_payload", lambda *a, **k: reach)
        monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
        monkeypatch.setattr(tools.node_facts, "facts_age", lambda node_id: 0.0)

        assert (
            preflight._upstream_unreachable(SimpleNamespace(id="node-b"), IMAGE) == ""
        )


class TestMovingTheHost:
    """Changing `image_registry.host` stops the old registry and starts the new."""

    @pytest.fixture
    def calls(self, nodes, monkeypatch):
        calls: list[tuple] = []
        monkeypatch.setattr(
            tools.registry,
            "stop",
            lambda settings=None, runner=None: calls.append(("stop", settings.host)),
        )
        monkeypatch.setattr(
            tools.registry,
            "ensure_running",
            lambda settings=None, runner=None: calls.append(("start", "now")),
        )
        return calls

    def test_control_to_a_node_stops_the_control_registry_and_starts_the_node_one(
        self, calls
    ):
        _host("node-b")
        registry.converge("control")
        assert calls == [("stop", "control"), ("start", "now")]

    def test_a_node_to_off_stops_it_and_starts_nothing(self, calls):
        _host("off")
        registry.converge("node-b")
        assert calls == [("stop", "node-b")]

    def test_a_node_to_control_stops_the_node_one_and_starts_the_control_one(
        self, calls
    ):
        _host("control")
        registry.converge("node-b")
        assert calls == [("stop", "node-b"), ("start", "now")]

    def test_nothing_is_stopped_when_the_host_did_not_move(self, calls):
        _host("control")
        registry.converge("control")
        assert calls == [("start", "now")]

    def test_a_failure_stopping_the_old_host_does_not_stop_the_new_one(
        self, nodes, monkeypatch
    ):
        started = []

        def boom(settings=None, runner=None):
            raise registry.RegistryError("node gone")

        monkeypatch.setattr(tools.registry, "stop", boom)
        monkeypatch.setattr(
            tools.registry, "ensure_running", lambda *a, **k: started.append(1)
        )
        _host("control")
        registry.converge("node-b")
        assert started == [1]

    def test_keeping_it_running_starts_a_configured_registry_that_is_down(self, calls):
        _host("node-b")
        registry.keep_running()
        assert calls == [("start", "now")]

    def test_keeping_it_running_leaves_off_alone(self, calls):
        _host("off")
        registry.keep_running()
        assert calls == []

    def test_a_default_install_with_no_registry_starts_nothing(self, calls):
        _host("")
        registry.keep_running()
        assert calls == []

    def test_a_default_registry_that_exists_and_is_down_is_started(
        self, calls, monkeypatch
    ):
        _host("")
        real = tools.registry.status
        monkeypatch.setattr(
            tools.registry,
            "status",
            lambda settings=None, **k: {**real(settings), "exists": True},
        )
        registry.keep_running()
        assert calls == [("start", "now")]

    def test_the_reconciler_sweep_never_starts_a_registry(self, nodes, monkeypatch):
        from spark_pulse.tools.reconciler import Reconciler

        _host("node-b")
        monkeypatch.setattr(
            tools.registry,
            "ensure_running",
            lambda *a, **k: pytest.fail("a sweep must not start the registry"),
        )
        monkeypatch.setattr(
            tools.registry,
            "keep_running",
            lambda *a, **k: pytest.fail("a sweep must not run the keep-alive"),
        )
        Reconciler().sweep()

    def test_the_keeper_runs_on_a_thread_of_its_own(self, monkeypatch):
        import threading

        asked = threading.Event()
        monkeypatch.setattr(registry, "KEEPER_INTERVAL_SECONDS", 0.01)
        monkeypatch.setattr(registry, "keep_running", lambda force=False: asked.set())
        registry.start_keeper()
        try:
            assert asked.wait(5)
        finally:
            registry.stop_keeper()


class TestARegistryTheNodeSaysIsUp:
    @pytest.fixture
    def node_up(self, nodes, monkeypatch):
        _host("node-b")
        calls: list[str] = []
        monkeypatch.setattr(registry, "_probe_failures", 0)
        monkeypatch.setattr(
            tools.registry,
            "status",
            lambda settings=None, **k: {"running": True, "exists": True},
        )
        monkeypatch.setattr(
            tools.registry, "stop", lambda *a, **k: calls.append("stop")
        )
        monkeypatch.setattr(
            tools.registry, "ensure_running", lambda *a, **k: calls.append("start")
        )
        return calls

    def test_a_blip_does_not_recreate_it(self, node_up, monkeypatch):
        monkeypatch.setattr(registry, "_answers", lambda s: False)
        registry.keep_running()
        registry.keep_running()
        assert node_up == []

    def test_an_answer_resets_the_count(self, node_up, monkeypatch):
        answers = iter([False, False, True, False, False])
        monkeypatch.setattr(registry, "_answers", lambda s: next(answers))
        for _ in range(5):
            registry.keep_running()
        assert node_up == []

    def test_three_failures_in_a_row_recreate_it_once(
        self, node_up, monkeypatch, caplog
    ):
        monkeypatch.setattr(registry, "_answers", lambda s: False)
        with caplog.at_level("WARNING"):
            for _ in range(registry.PROBE_FAILURES_BEFORE_RECREATE):
                registry.keep_running()
        assert node_up == ["stop", "start"]
        assert "recreating it" in caplog.text


class TestOneLock:
    def test_a_host_change_and_the_keep_alive_cannot_overlap(self, nodes, monkeypatch):
        import threading

        _host("node-b")
        entered = threading.Event()
        monkeypatch.setattr(
            tools.registry, "status", lambda *a, **k: entered.set() or {"running": True}
        )
        monkeypatch.setattr(registry, "_answers", lambda s: True)
        with registry._LIFECYCLE:
            worker = threading.Thread(target=registry.keep_running)
            worker.start()
            assert not entered.wait(0.3)  # held out while the lock is taken
        worker.join(5)
        assert entered.is_set()

    @pytest.mark.parametrize(
        "name", ["start", "stop", "ensure_running", "converge", "keep_running"]
    )
    def test_every_way_of_moving_the_container_takes_it(self, name):
        assert hasattr(getattr(registry, name), "__wrapped__"), name


class TestTheAgentsRealStatus:
    """What `get_container_status` puts in `state_json` on the wire.

    The Rust agent serialises bollard's `ContainerState`, whose fields are
    Docker's own inspect names (`ExitCode`, `Status`, ...) and which leaves a
    field out when it is unset.
    """

    @staticmethod
    def _over_the_wire(state: dict, status: str = "exited") -> dict:
        import json

        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import codec

        message = pb.ContainerStatus(
            status=status, running=status == "running", state_json=json.dumps(state)
        )
        return codec.decode_container_status(message)

    def _copy(self, settings, decoded):
        service = FakeService()
        service.get_container_status = lambda name: decoded
        service.get_logs = lambda name, tail=40: "log tail"
        return registry.AgentRunner(settings, service)(
            ["docker", "run", "--rm", registry.SKOPEO_IMAGE, "copy"], 5
        )

    @pytest.fixture
    def settings(self, nodes):
        _host("node-b")
        return registry.load_settings()

    def test_a_clean_exit(self, settings):
        decoded = self._over_the_wire(
            {"Status": "exited", "Running": False, "ExitCode": 0, "Pid": 0}
        )
        assert self._copy(settings, decoded).ok

    def test_a_failed_exit_carries_its_code_and_log(self, settings):
        decoded = self._over_the_wire(
            {"Status": "exited", "Running": False, "ExitCode": 1, "Error": ""}
        )
        result = self._copy(settings, decoded)
        assert result.returncode == 1 and "log tail" in result.message

    def test_an_exit_code_the_agent_left_out_is_not_success(self, settings):
        decoded = self._over_the_wire({"Status": "exited", "Running": False})
        result = self._copy(settings, decoded)
        assert result.returncode == 1 and "without an exit code" in result.message

    def test_saving_a_new_host_converges_in_the_background(
        self, client, nodes, monkeypatch
    ):
        import threading

        done = threading.Event()
        moved: list[str] = []

        def converge(previous):
            moved.append(previous)
            done.set()

        monkeypatch.setattr(tools.registry, "converge", converge)
        response = client.put("/api/settings", json={"image_registry": {"host": "off"}})
        assert response.status_code == 200
        assert done.wait(5) and moved == ["control"]

    def test_saving_the_same_host_moves_nothing(self, client, nodes, monkeypatch):
        monkeypatch.setattr(
            tools.registry,
            "converge",
            lambda previous: pytest.fail("the host did not change"),
        )
        client.put("/api/settings", json={"image_registry": {"host": "control"}})

    def test_a_node_awaiting_approval_cannot_host(self, client):
        node = tools.node_registry.add_node(
            name="c", address="10.9.9.3", state="awaiting_approval"
        )
        response = client.put(
            "/api/settings", json={"image_registry": {"host": node.id}}
        )
        assert response.status_code == 400
