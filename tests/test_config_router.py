"""Unit tests for the /api/config endpoint."""

from __future__ import annotations

from spark_pulse.app import create_app
from spark_pulse.config import config


class TestApiConfigEndpoint:
    """Tests for the /api/config endpoint."""

    def test_config_no_auth_fields(self, monkeypatch):
        """Config should include auth_enabled so frontend can distinguish disabled vs not-authenticated."""
        monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
        # Auth on now demands a complete OIDC config — the app refuses to start
        # half-configured rather than serve every request unauthenticated.
        monkeypatch.setitem(config._data, "oidc_provider_url", "https://issuer.example")
        monkeypatch.setitem(config._data, "oidc_client_id", "client-id")
        monkeypatch.setitem(config._data, "oidc_client_secret", "secret")

        app = create_app()
        from fastapi.testclient import TestClient

        client = TestClient(app)

        resp = client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "auth_enabled" in data
        # oidc_configured is not exposed — frontend uses auth_enabled + 401 handling
        assert "oidc_configured" not in data

    def test_config_returns_mcp_enabled(self, monkeypatch):
        """Config should report mcp_enabled status."""
        monkeypatch.setitem(config._data, "mcp_enabled", True)

        app = create_app()
        from fastapi.testclient import TestClient

        client = TestClient(app)

        resp = client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["mcp_enabled"] is True

    def test_config_no_longer_carries_a_second_cluster_enabled(self):
        """The setting itself is real and lives in `/api/settings`.

        This payload carried a second copy of it that no component read. Two
        sources for one switch is how a live setting comes to look inert: a
        reader picks the wrong one and sees a value that never changes.
        """
        app = create_app()
        from fastapi.testclient import TestClient

        client = TestClient(app)

        assert "cluster_enabled" not in client.get("/api/config").json()

    def test_config_reports_simulation_mode_from_is_simulation(self, monkeypatch):
        """simulation_mode must reflect tools.is_simulation(), not a hardcoded constant.

        Would fail if the endpoint returned a literal ``True``/``False`` instead
        of calling through to ``is_simulation()``.
        """
        import spark_pulse.routers.config as config_router

        app = create_app()
        from fastapi.testclient import TestClient

        client = TestClient(app)

        monkeypatch.setattr(config_router, "is_simulation", lambda: False)
        assert client.get("/api/config").json()["simulation_mode"] is False

        monkeypatch.setattr(config_router, "is_simulation", lambda: True)
        assert client.get("/api/config").json()["simulation_mode"] is True

    def test_the_playground_is_on_unless_turned_off(self, monkeypatch):
        """On as shipped and with no key stored; a stored ``false`` or the
        variable turns it off. Benchmarks, which load a machine, stay opt-in."""
        import yaml
        from pathlib import Path

        import spark_pulse.config as config_module

        shipped = yaml.safe_load(
            (Path(config_module.__file__).parent / "config.yaml").read_text()
        )
        assert shipped["playground_enabled"] is True
        assert shipped["benchmarking_enabled"] is False

        monkeypatch.delenv("SPARK_PULSE_PLAYGROUND_ENABLED", raising=False)
        monkeypatch.delitem(config._data, "playground_enabled", raising=False)
        assert config.playground_enabled is True
        monkeypatch.setitem(config._data, "playground_enabled", False)
        assert config.playground_enabled is False
        monkeypatch.setitem(config._data, "playground_enabled", True)
        monkeypatch.setenv("SPARK_PULSE_PLAYGROUND_ENABLED", "false")
        assert config.playground_enabled is False
