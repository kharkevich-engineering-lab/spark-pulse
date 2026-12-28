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

    @pytest.mark.parametrize("value", ["off", "OFF", " off ", "false", "0", "No"])
    def test_the_env_var_turns_it_off(self, monkeypatch, value):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", value)
        assert config.control_agent == "off"
        assert config.control_agent_enabled is False

    @pytest.mark.parametrize("value", ["banana", "maybe", "none", "of"])
    def test_an_unrecognised_spelling_fails_closed(self, monkeypatch, value):
        from spark_pulse.config import ControlAgentError, assert_safe_startup

        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", value)
        with pytest.raises(ControlAgentError, match=value) as raised:
            config.control_agent  # noqa: B018
        assert "auto" in str(raised.value) and "off" in str(raised.value)
        with pytest.raises(ControlAgentError):
            assert_safe_startup()

    def test_start_and_install_refuse_a_typo_naming_it(self, monkeypatch, tmp_path):
        from unittest.mock import patch

        from spark_pulse import service

        with monkeypatch.context() as scoped:
            scoped.setenv("SPARK_PULSE_CONTROL_AGENT", "of")
            started = CliRunner().invoke(cli.main, ["start", "--dry-run"])
        assert started.exit_code == 2 and "'of'" in started.output
        settings = tmp_path / "settings.json"
        settings.write_text('{"control_plane": {"agent": "of"}}')
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with patch.object(cli, "install_systemd") as install:
            installed = CliRunner().invoke(cli.main, ["install"])
        assert installed.exit_code == 2 and "'of'" in installed.output
        install.assert_not_called()

    @pytest.mark.parametrize("value", ["auto", "ON", "true", "yes", "1"])
    def test_the_on_spellings_are_auto(self, monkeypatch, value):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", value)
        assert config.control_agent == "auto"

    def test_the_settings_file_uses_the_same_parser(self, monkeypatch):
        monkeypatch.setitem(config._data, "control_plane", {"agent": "No"})
        assert config.control_agent == "off"

    def test_a_yaml_boolean_false_is_off(self, monkeypatch):
        monkeypatch.setitem(config._data, "control_plane", {"agent": False})
        assert config.control_agent == "off"

    @pytest.mark.parametrize("block", ["off", None, ["x"], 3])
    def test_a_malformed_block_reads_as_auto(self, monkeypatch, block):
        monkeypatch.setitem(config._data, "control_plane", block)
        assert config.control_agent == "auto"

    def test_settings_json_is_read_when_the_env_is_unset(self, monkeypatch):
        monkeypatch.setitem(config._data, "control_plane", {"agent": "off"})
        assert config.control_agent == "off"

    def test_the_flag_is_the_same_as_off(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        monkeypatch.setattr(cli.os, "execv", lambda *a: None)
        result = CliRunner().invoke(cli.main, ["start", "--control-only"])
        assert result.exit_code == 0
        assert os.environ["SPARK_PULSE_CONTROL_AGENT"] == "off"

    def test_a_dry_run_changes_nothing(self, monkeypatch):
        monkeypatch.delenv("SPARK_PULSE_CONTROL_AGENT", raising=False)
        CliRunner().invoke(cli.main, ["start", "--control-only", "--dry-run"])
        assert "SPARK_PULSE_CONTROL_AGENT" not in os.environ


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

        async def stop_here(**kwargs):
            calls.update(kwargs)
            raise RuntimeError("stop")

        monkeypatch.setattr(agent_runtime, "start_runtime", stop_here)
        with pytest.raises(RuntimeError):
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

    def test_a_stale_control_row_with_a_real_id_is_not_in_the_fleet(
        self, off_client, monkeypatch
    ):
        from spark_pulse import tools

        stale = real_registry.add_node(name="old", is_control_plane=True)
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(
            tools.node_registry,
            "list_nodes",
            lambda: [stale, *peers],
        )
        asked = []
        monkeypatch.setattr(
            recipe_fit, "node_capacity", lambda *a: asked.append(a) or None
        )
        fleet = recipe_fit.fleet(with_memory=True) or []
        assert stale.id not in {n.id for n in fleet}
        assert "control" not in {n.id for n in fleet}
        assert all(a[0] != stale.id for a in asked)
        body = off_client.get("/api/settings").json()
        assert body["cluster"]["node_count"] == len(peers)

    def test_platforms_of_no_nodes_is_the_peers_the_planner_can_pick(
        self, off, monkeypatch
    ):
        from types import SimpleNamespace

        from spark_pulse import tools

        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "control-only")
        mock_registry.reset()
        platforms = {"spark-02": "linux/arm64", "spark-03": "linux/amd64"}
        by_id = {n.id: platforms[n.name] for n in mock_registry.list_nodes()}
        monkeypatch.setattr(
            tools.node_facts,
            "facts_for",
            lambda node_id: SimpleNamespace(platform=by_id.get(node_id, "")),
        )
        # The planner's default: the lowest-id peers the recipe needs.
        assert {n.platform for n in recipe_fit.platforms_of([])} == {"linux/arm64"}
        assert {n.platform for n in recipe_fit.platforms_of([], 2)} == {
            "linux/arm64",
            "linux/amd64",
        }

    def test_the_default_placement_says_nothing_of_the_control_node(self, off_client):
        recipe = next(
            r["id"]
            for r in off_client.get("/api/recipes").json()
            if r.get("engine") == "vllm" and not r.get("cluster_only")
        )
        plan = off_client.post("/api/deployments/plan", json={"recipe_id": recipe})
        assert plan.status_code == 200, plan.text
        assert not any("agent of its own" in w for w in plan.json()["warnings"])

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

    def test_the_control_only_fleet_loses_its_control_row_too(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "control-only")
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        mock_registry.reset()
        assert {n.name for n in mock_registry.list_nodes()} == {"spark-02", "spark-03"}


class TestControlOnlyDetails:
    def test_the_announcement_carries_no_node_id(self, off, monkeypatch):
        from spark_pulse import tools

        seen = []
        monkeypatch.setattr(
            tools.discovery, "announce_self", lambda *a: seen.append(a) or False
        )
        with TestClient(create_app()):
            pass
        assert seen and seen[0][0] == ""

    def test_the_install_address_is_the_one_discovery_reports_and_is_logged(
        self, off, monkeypatch, caplog
    ):
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(
            server=SimpleNamespace(
                names=["localhost", "127.0.0.1", "10.1.2.3", "192.168.9.9"]
            )
        )
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "192.168.9.9"
        )
        with caplog.at_level("INFO", logger=nodes_router.__name__):
            assert nodes_router._control_address() == "192.168.9.9"
        assert "discovery reports" in caplog.text

    def test_a_detected_address_the_certificate_does_not_cover_is_not_offered(
        self, off, monkeypatch
    ):
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(server=SimpleNamespace(names=["127.0.0.1"]))
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "192.168.9.9"
        )
        assert nodes_router._control_address() == ""

    def test_the_env_file_of_a_control_only_install_says_off(
        self, monkeypatch, tmp_path
    ):
        from spark_pulse import service

        env = tmp_path / "pulse.env"
        monkeypatch.setattr(service, "_get_env_file", lambda scope: env)
        monkeypatch.setattr(service, "_get_unit_dir", lambda scope: tmp_path)
        monkeypatch.setattr(service, "_get_service_dir", lambda scope: tmp_path / "w")
        monkeypatch.setattr(service, "_get_package_dir", lambda: tmp_path / "p")
        monkeypatch.setattr(service, "_run_cmd", lambda *a, **k: None)
        service.install_systemd(scope="user", start=False, control_only=True)
        assert "SPARK_PULSE_CONTROL_AGENT=off" in env.read_text()
        # A reinstall that does not change the role leaves the line alone ...
        service.install_systemd(scope="user", start=False)
        assert "SPARK_PULSE_CONTROL_AGENT=off" in env.read_text()
        # ... and one that explicitly does removes it.
        service.install_systemd(scope="user", start=False, role_changed=True)
        assert "CONTROL_AGENT" not in env.read_text()


class TestControlOnlyThirdReview:
    def test_the_route_address_wins_and_bridges_are_skipped(self, off, monkeypatch):
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(
            server=SimpleNamespace(
                names=["127.0.0.1", "172.17.0.1", "10.1.2.3", "10.9.9.9"]
            )
        )
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "10.9.9.9"
        )
        assert nodes_router._control_address() == "10.9.9.9"
        # A detected address the certificate does not cover gives way to the
        # certificate name on the peer's own subnet, never a guess.
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "10.7.7.7"
        )
        assert nodes_router._control_address("10.1.2.50") == "10.1.2.3"
        assert nodes_router._control_address("10.5.5.5") == ""
        assert nodes_router._control_address() == ""
        iface = SimpleNamespace(name="br-abc", ip="10.1.2.3")
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_network_interfaces", lambda: [iface]
        )
        assert nodes_router._control_address("10.1.2.50") == ""

    def test_an_ipv6_address_is_never_handed_out(self, off, monkeypatch):
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(server=SimpleNamespace(names=["::1", "fd00::5"]))
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "fd00::5"
        )
        assert nodes_router._control_address() == ""

    def test_discovery_drops_this_machines_own_announcement(
        self, off_client, monkeypatch
    ):
        from spark_pulse import tools
        from spark_pulse.tools.discovery import DiscoveredPeer

        mine = DiscoveredPeer(address="10.7.7.7", port=8100, service="s", hostname="me")
        other = DiscoveredPeer(address="10.8.8.8", port=8100, service="s", hostname="o")
        monkeypatch.setattr(
            tools.discovery, "browse_peers", lambda timeout=3.0: [mine, other]
        )
        monkeypatch.setattr(
            tools.node_service, "is_local_address", lambda a: a == "10.7.7.7"
        )
        peers = off_client.get("/api/nodes/discover").json()["peers"]
        assert [p["address"] for p in peers] == ["10.8.8.8"]

    def test_fabric_leaves_a_stale_control_row_out(self, off_client, monkeypatch):
        from spark_pulse import tools
        from spark_pulse.routers import fabric

        stale = real_registry.add_node(name="old", is_control_plane=True)
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [stale, *peers])
        fabrics = fabric._node_fabrics(None)
        assert stale.id not in {f.node_id for f in fabrics}
        assert len(fabrics) == len(peers)

    def test_the_doctor_on_a_stale_control_row_is_refused_not_asked(
        self, off_client, monkeypatch
    ):
        from spark_pulse import tools

        stale = real_registry.add_node(name="old", is_control_plane=True)
        monkeypatch.setattr(tools.node_registry, "get_node", lambda i: stale)
        response = off_client.get(f"/api/nodes/{stale.id}/doctor")
        assert response.status_code == 409
        assert "not connected" in response.json()["detail"]

    def test_the_registry_is_unavailable_with_the_reason(self, off_client):
        status = off_client.get("/api/images/registry").json()
        assert status["available"] is False
        assert status["error"] is None and status["reason_code"] == "control_only"
        for path, body in (
            ("/api/images/registry/start", {}),
            ("/api/images/registry/seed", {"ref": "x/y:1"}),
            ("/api/images/sync", {"ref": "x/y:1", "nodes": ["10.0.0.11"]}),
        ):
            response = off_client.post(path, json=body)
            assert response.status_code == 409, path
            assert "control-only" in response.json()["detail"]
        env = off_client.get("/api/settings").json()["environment"]
        assert env["image_registry"]["available"] is False
        assert env["image_registry"]["reason"] == "control_only"
        assert status["reason_code"] == "control_only"

    def test_a_deploy_never_pulls_through_a_registry(self, off):
        from spark_pulse.tools.backends.docker import images

        ref = "ghcr.io/a/b@sha256:" + "0" * 64
        assert images._relayed_source("10.0.0.11", ref) is None

    @pytest.mark.parametrize("value", ["disabled", "Control-Only"])
    def test_more_spellings_of_off(self, monkeypatch, value):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", value)
        assert config.control_agent == "off"

    def test_an_empty_env_var_is_unset(self, monkeypatch):
        monkeypatch.setitem(config._data, "control_plane", {"agent": "off"})
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "  ")
        assert config.control_agent == "off"
        monkeypatch.setitem(config._data, "control_plane", {"agent": "auto"})
        assert config.control_agent == "auto"

    def test_install_persists_before_the_unit_starts_and_a_plain_reinstall_keeps_it(
        self, monkeypatch, tmp_path
    ):
        from unittest.mock import patch

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        seen = []

        def starts(**kwargs):
            seen.append(settings.exists() and "off" in settings.read_text())

        with patch.object(cli, "install_systemd", side_effect=starts) as install:
            CliRunner().invoke(cli.main, ["install", "--control-only"])
            assert seen == [True], "the setting is on disk before the unit starts"
            assert install.call_args.kwargs["control_only"] is True
            install.reset_mock()
            CliRunner().invoke(cli.main, ["install"])
            assert install.call_args.kwargs["control_only"] is True
            install.reset_mock()
            CliRunner().invoke(cli.main, ["install", "--with-agent"])
            assert install.call_args.kwargs["control_only"] is False
            assert "control_plane" not in settings.read_text()
            install.reset_mock()
            CliRunner().invoke(cli.main, ["install"])
            assert install.call_args.kwargs["control_only"] is False

    def test_a_corrupt_settings_file_stops_the_install_and_is_left_alone(
        self, monkeypatch, tmp_path
    ):
        from unittest.mock import patch

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        settings.write_text("{not json")
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with patch.object(cli, "install_systemd") as install:
            result = CliRunner().invoke(cli.main, ["install", "--control-only"])
        assert result.exit_code == 1
        assert str(settings) in result.output
        install.assert_not_called()
        assert settings.read_text() == "{not json"

    def test_persisting_keeps_other_settings_mode_and_is_atomic(
        self, monkeypatch, tmp_path
    ):
        import json
        import os

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"hf_token_set": True}))
        settings.chmod(0o640)
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        service.persist_control_only(None, True)
        assert json.loads(settings.read_text()) == {
            "hf_token_set": True,
            "control_plane": {"agent": "off"},
        }
        assert (settings.stat().st_mode & 0o777) == 0o640
        assert os.listdir(tmp_path) == ["settings.json"], "no temp file is left"

    def test_a_non_object_settings_file_is_refused(self, monkeypatch, tmp_path):
        from spark_pulse import service

        settings = tmp_path / "settings.json"
        settings.write_text("[1, 2]")
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with pytest.raises(service.SettingsFileError):
            service.persist_control_only(None, True)
        assert settings.read_text() == "[1, 2]"

    @pytest.mark.parametrize(
        "value", ["off", "OFF", "false", "no", "disabled", "control-only", False]
    )
    def test_read_control_only_takes_the_configs_spellings(
        self, monkeypatch, tmp_path, value
    ):
        import json

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"control_plane": {"agent": value}}))
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        assert service.read_control_only(None) is True

    def test_persisting_writes_only_under_the_invoking_home(
        self, monkeypatch, tmp_path
    ):
        import getpass
        import os

        from spark_pulse import service

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(getpass, "getuser", lambda: "invoker")
        assert service._settings_path("invoker") == (
            home / ".config" / "spark-pulse" / "settings.json"
        )
        service.persist_control_only("invoker", True)
        assert service.read_control_only("invoker") is True
        assert (home / ".config" / "spark-pulse" / "settings.json").is_file()
        real = os.path.join(os.environ["HOME"], ".config")
        assert str(home) in real

    def test_persisting_chowns_the_directories_it_made(self, monkeypatch, tmp_path):
        import os
        import pwd
        from types import SimpleNamespace

        from spark_pulse import service

        home = tmp_path / "svc"
        home.mkdir()
        monkeypatch.setattr(
            service,
            "_settings_path",
            lambda user: home / ".config" / "spark-pulse" / "settings.json",
        )
        monkeypatch.setattr(
            pwd, "getpwnam", lambda user: SimpleNamespace(pw_uid=1234, pw_gid=4321)
        )
        owned = []
        monkeypatch.setattr(
            os, "chown", lambda path, uid, gid: owned.append((path, uid, gid))
        )
        service.persist_control_only("svc", True)
        paths = {str(p) for p, _, _ in owned}
        assert str(home / ".config") in paths
        assert str(home / ".config" / "spark-pulse") in paths
        assert any(p.startswith(str(home / ".config" / "spark-pulse")) for p in paths)
        assert str(home) not in paths, "an existing directory is left as it was"

    def test_uninstall_leaves_settings_json_alone(self, monkeypatch, tmp_path):
        from unittest.mock import patch

        from spark_pulse import service

        monkeypatch.setenv("HOME", str(tmp_path))
        service.persist_control_only(None, True)
        with patch.object(cli, "uninstall_systemd"):
            result = CliRunner().invoke(cli.main, ["uninstall"])
        assert result.exit_code == 0
        assert service.read_control_only(None) is True

    def test_a_blank_or_missing_agent_is_auto(self, monkeypatch):
        for block in ({"agent": None}, {"agent": " "}, {}):
            monkeypatch.setitem(config._data, "control_plane", block)
            assert config.control_agent == "auto"

    def test_the_stale_row_is_reported_inert(self, off_client, monkeypatch):
        from spark_pulse import tools

        stale = real_registry.add_node(name="old", is_control_plane=True)
        assert tools.node_registry.is_inert_control(stale)
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [stale, *peers])
        rows = off_client.get("/api/nodes").json()
        row = next(r for r in rows if r["id"] == stale.id)
        assert row["schedulable"] is False
        assert row["agent"]["connected"] is False
        assert row["state"] == "unknown"
        assert row["outbound"]["huggingface"] == "unknown"

    def test_discovery_filters_this_machine_even_with_a_stale_row(
        self, off_client, monkeypatch
    ):
        from spark_pulse import tools
        from spark_pulse.tools.discovery import DiscoveredPeer

        stale = real_registry.add_node(name="old", is_control_plane=True)
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [stale, *peers])
        mine = DiscoveredPeer(address="10.7.7.7", port=8100, service="s", hostname="me")
        monkeypatch.setattr(tools.discovery, "browse_peers", lambda timeout=3.0: [mine])
        monkeypatch.setattr(tools.node_service, "is_local_address", lambda a: True)
        assert off_client.get("/api/nodes/discover").json()["peers"] == []

    def test_the_lookup_error_names_control_only_only_when_it_is(self, monkeypatch):
        from spark_pulse.agent.runtime import ControlPlaneRuntime
        from spark_pulse.tools.node_service import control_node

        runtime = ControlPlaneRuntime.__new__(ControlPlaneRuntime)
        runtime.local = None
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        with pytest.raises(LookupError, match="control-only"):
            runtime.service_for(control_node())
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        with pytest.raises(LookupError, match="no enrolled agent"):
            runtime.service_for(control_node())


class TestControlOnlySeventhReview:
    def _check(self, row):
        import importlib

        preflight = importlib.import_module("spark_pulse.tools.preflight")
        target = preflight.NodeTarget("n1", "spark-02", "10.0.0.12")
        ctx = preflight._Context(
            plan={"image_ref": "ghcr.io/x/y:1"},
            targets=[target],
            facts={},
            image_rows={"n1": row},
            model_rows={},
            hub_dir="",
            image_bytes=0,
            model_bytes=0,
            wanted_digest="sha256:aa",
            image_bytes_by_node={"n1": 5_000_000_000},
        )
        return preflight._check_image(target, ctx)

    @pytest.mark.parametrize(
        "row", [{}, {"present": True, "digest": "sha256:bb", "matches": False}]
    )
    def test_the_image_remedy_never_points_at_the_registry(self, off, row):
        check = self._check(row)
        text = f"{check.observed} {check.remedy}"
        assert "upstream" in text
        assert "/api/images/sync" not in text
        assert "registry" not in text
        assert "will transfer" not in text

    def test_with_an_agent_the_registry_advice_stays(self, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        check = self._check({})
        assert "/api/images/sync" in check.remedy
        assert "will transfer" in check.observed

    def test_stop_is_allowed_and_status_inspects_the_container(self, off_client):
        stopped = off_client.post("/api/images/registry/stop")
        assert stopped.status_code == 200
        body = stopped.json()
        assert body["available"] is False and body["reason_code"] == "control_only"
        assert "exists" in body and body["running"] is False

    def test_one_is_auto_when_zero_is_off(self):
        from spark_pulse.config import parse_control_agent

        assert parse_control_agent("0") == "off"
        assert parse_control_agent("1") == "auto"

    def test_install_resolves_the_default_user_once(self, monkeypatch):
        from unittest.mock import patch

        from spark_pulse import service

        monkeypatch.setenv("USER", "someone")
        assert service.default_service_user() == "someone"
        seen = []
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(
                cli, "persist_control_only", side_effect=lambda u, on: seen.append(u)
            ),
            patch.object(cli, "read_control_only", return_value=False),
        ):
            CliRunner().invoke(cli.main, ["install", "--control-only"])
        assert seen == ["someone"]
        assert install.call_args.kwargs["user"] == "someone"


class TestControlOnlyEighthReview:
    def test_naming_this_machine_is_refused_with_no_control_row(self, off, monkeypatch):
        from spark_pulse.tools import intent
        from spark_pulse.tools.runtime_errors import NativeRuntimeError

        monkeypatch.setattr(intent, "_is_local", lambda a: a == "10.9.9.9")
        with pytest.raises(NativeRuntimeError, match="runs no agent of its own"):
            intent._apply_schedulable(["10.9.9.9"], {}, [])

    def test_naming_this_machine_is_refused_with_a_stale_control_row(
        self, off, monkeypatch
    ):
        from spark_pulse import tools
        from spark_pulse.tools import intent
        from spark_pulse.tools.runtime_errors import NativeRuntimeError

        stale = real_registry.add_node(
            name="old", address="10.0.0.1", is_control_plane=True
        )
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [stale, *peers])
        with pytest.raises(NativeRuntimeError, match="control-only"):
            intent._apply_schedulable(["10.0.0.1"], {}, [])

    def test_a_peer_is_still_accepted(self, off):
        from spark_pulse.tools import intent

        peer = next(n for n in mock_registry.list_nodes() if n.schedulable)
        assert intent._apply_schedulable([peer.address], {}, []) == [peer.address]

    def test_a_failed_install_restores_the_previous_setting(
        self, monkeypatch, tmp_path
    ):
        from unittest.mock import patch

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with patch.object(cli, "install_systemd", side_effect=PermissionError):
            result = CliRunner().invoke(cli.main, ["install", "--control-only"])
        assert result.exit_code == 1
        assert not service.read_control_only(None), "restored to the previous value"
        # And the other way round: --with-agent that fails keeps control-only.
        service.persist_control_only(None, True)
        with patch.object(cli, "install_systemd", side_effect=PermissionError):
            CliRunner().invoke(cli.main, ["install", "--with-agent"])
        assert service.read_control_only(None) is True

    def test_a_symlinked_settings_file_has_its_target_replaced(
        self, monkeypatch, tmp_path
    ):
        import json

        from spark_pulse import service

        target = tmp_path / "real.json"
        target.write_text(json.dumps({"keep": 1}))
        link = tmp_path / "settings.json"
        link.symlink_to(target)
        monkeypatch.setattr(service, "_settings_path", lambda user: link)
        service.persist_control_only(None, True)
        assert link.is_symlink(), "the link itself is kept"
        assert json.loads(target.read_text())["control_plane"] == {"agent": "off"}
        assert json.loads(target.read_text())["keep"] == 1

    def test_the_status_asks_no_docker_unless_stop_needs_it(self, off, monkeypatch):
        import importlib

        real = importlib.import_module("spark_pulse.tools.registry")

        calls = []

        def inspect(settings, runner=None):
            calls.append(1)
            return None

        monkeypatch.setattr(real, "_inspect_container", inspect)
        status = real.status()
        assert calls == [] and status["available"] is False
        assert status["upstream"] == "" and status["proxy_ttl"] == ""
        import shutil

        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker")
        real.stop()
        assert calls, "stop does inspect, to remove a leftover container"


class TestControlOnlyNinthReview:
    def test_the_default_target_is_the_planners_not_an_unschedulable_amd64_peer(
        self, off, monkeypatch
    ):
        from types import SimpleNamespace

        from spark_pulse import tools
        from spark_pulse.tools import intent

        monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "control-only")
        mock_registry.reset()
        peers = sorted(
            (n for n in mock_registry.list_nodes() if not n.is_control_plane),
            key=lambda n: n.id,
        )
        assert len(peers) >= 2
        first, second = peers[0], peers[1]
        mock_registry.update_node(first.id, schedulable=False)
        platforms = {first.id: "linux/amd64"}
        monkeypatch.setattr(
            tools.node_facts,
            "facts_for",
            lambda node_id: SimpleNamespace(
                platform=platforms.get(node_id, "linux/arm64")
            ),
        )
        planned = intent._apply_schedulable([], {}, [])
        targets = recipe_fit.platforms_of([], 1)
        assert planned == [second.address]
        assert [t.id for t in targets] == [second.id]
        assert {t.platform for t in targets} == {"linux/arm64"}
        refusal = recipe_fit.platform_refusal(
            "vllm", "default", ["linux/arm64"], targets
        )
        assert refusal == ""


class TestControlOnlyNinthReviewRemovalAndStop:
    def test_a_stale_control_row_can_be_forgotten_only_when_control_only(
        self, monkeypatch
    ):
        mock_registry.reset()
        control = next(n for n in mock_registry.list_nodes() if n.is_control_plane)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        with pytest.raises(ValueError):
            mock_registry.remove_node(control.id)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        assert mock_registry.remove_node(control.id).id == control.id

    def test_the_real_registry_forgets_a_stale_control_row(self, monkeypatch):
        stale = real_registry.add_node(name="old", is_control_plane=True)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        with pytest.raises(ValueError):
            real_registry.remove_node(stale.id)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        assert real_registry.remove_node(stale.id).id == stale.id

    def test_stop_without_a_docker_cli_runs_nothing_in_control_only(
        self, off, monkeypatch
    ):
        import importlib
        import shutil

        real = importlib.import_module("spark_pulse.tools.registry")
        monkeypatch.setattr(shutil, "which", lambda name: None)

        def boom(*args, **kwargs):
            raise AssertionError("no docker should be asked")

        monkeypatch.setattr(real, "_inspect_container", boom)
        status = real.stop()
        assert status["available"] is False and status["reason_code"] == "control_only"


class TestControlOnlyTenthReview:
    def test_the_fleet_does_not_count_an_inert_control_row(self, off, monkeypatch):
        from spark_pulse import tools

        stale = real_registry.add_node(
            name="old", address="10.0.0.1", is_control_plane=True
        )
        peers = list(mock_registry.list_nodes())
        monkeypatch.setattr(tools.node_registry, "list_nodes", lambda: [stale, *peers])
        ids = {n.id for n in recipe_fit.fleet(with_memory=True)}
        assert stale.id not in ids and "control" not in ids
        assert ids == {p.id for p in peers if p.schedulable}

    def test_stop_with_an_unreachable_daemon_returns_the_status_in_control_only(
        self, off, monkeypatch
    ):
        import importlib
        import shutil

        real = importlib.import_module("spark_pulse.tools.registry")
        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/docker")

        def down(settings, runner=None):
            raise real.RegistryError("permission denied on the docker socket")

        monkeypatch.setattr(real, "_inspect_container", down)
        status = real.stop()
        assert status["reason_code"] == "control_only"

    def test_a_hostname_peer_is_resolved_before_the_subnet_compare(
        self, off, monkeypatch
    ):
        import socket
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(
            server=SimpleNamespace(names=["127.0.0.1", "10.1.2.3"])
        )
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "10.7.7.7"
        )
        monkeypatch.setattr(socket, "gethostbyname", lambda host: "10.1.2.50")
        assert nodes_router._control_address("spark-02.local") == "10.1.2.3"
        monkeypatch.setattr(
            socket, "gethostbyname", lambda host: (_ for _ in ()).throw(OSError())
        )
        assert nodes_router._control_address("spark-02.local") == ""

    def test_the_bridge_scan_is_only_made_for_a_candidate(self, off, monkeypatch):
        from types import SimpleNamespace

        from spark_pulse.routers import nodes as nodes_router

        runtime = SimpleNamespace(server=SimpleNamespace(names=["127.0.0.1"]))
        monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
        monkeypatch.setattr(
            nodes_router.tools.discovery, "detect_local_ip", lambda: "10.7.7.7"
        )

        def scan():
            raise AssertionError("no candidate, so no interface scan")

        monkeypatch.setattr(nodes_router, "_bridge_addresses", scan)
        assert nodes_router._control_address("10.1.2.50") == ""


class TestControlOnlyEleventhReview:
    def test_the_flag_is_applied_before_validating_and_a_dry_run_leaves_the_env(
        self, monkeypatch
    ):
        with monkeypatch.context() as scoped:
            scoped.setenv("SPARK_PULSE_CONTROL_AGENT", "of")
            result = CliRunner().invoke(
                cli.main, ["start", "--control-only", "--dry-run"]
            )
            assert result.exit_code == 0, result.output
            assert "SPARK_PULSE_CONTROL_AGENT=off" in result.output
            assert os.environ["SPARK_PULSE_CONTROL_AGENT"] == "of"

    def test_an_explicit_flag_replaces_an_unreadable_old_value(
        self, monkeypatch, tmp_path
    ):
        from unittest.mock import patch

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        settings.write_text('{"control_plane": {"agent": "of"}, "keep": 1}')
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with patch.object(cli, "install_systemd") as install:
            result = CliRunner().invoke(cli.main, ["install", "--control-only"])
        assert result.exit_code == 0, result.output
        assert install.call_args.kwargs["control_only"] is True
        assert service.read_control_only(None) is True
        assert '"keep": 1' in settings.read_text()

    def test_an_unknown_service_user_is_refused_not_redirected_to_this_home(
        self, monkeypatch
    ):
        from spark_pulse import service

        with pytest.raises(service.SettingsFileError, match="no-such-account-xyz"):
            service.persist_control_only("no-such-account-xyz", True)
        with pytest.raises(service.SettingsFileError):
            service.read_control_only("no-such-account-xyz")

    def test_the_cli_names_the_unknown_service_user(self):
        from unittest.mock import patch

        with patch.object(cli, "install_systemd") as install:
            result = CliRunner().invoke(
                cli.main,
                ["install", "--control-only", "--service-user", "no-such-account-xyz"],
            )
        assert result.exit_code == 1 and "no-such-account-xyz" in result.output
        install.assert_not_called()

    def test_a_failed_install_does_not_claim_a_rollback(self, monkeypatch, tmp_path):
        from unittest.mock import patch

        from spark_pulse import service

        settings = tmp_path / "settings.json"
        monkeypatch.setattr(service, "_settings_path", lambda user: settings)
        with patch.object(cli, "install_systemd", side_effect=PermissionError):
            result = CliRunner().invoke(cli.main, ["install", "--control-only"])
        assert result.exit_code == 1
        assert "may already be written" in result.output
        assert "rolled back" not in result.output
