"""Behaviour of the `spark-pulse` Click CLI.

Every external effect is mocked at its boundary: ``os.execv`` for ``start``,
the ``spark_pulse.service`` helpers for the systemd commands, and
``spark_pulse.tools.oci_registry`` for the ``recipes``/``oci`` groups. Nothing
here starts a server, talks to systemd, or reaches the network.

`tests/test_cli_recipes_validate.py` owns `spark-pulse recipes validate`.
"""

from __future__ import annotations

import json
import os
import sys
import time
import types
from unittest.mock import Mock, call, patch

import pytest
from click.testing import CliRunner

from spark_pulse import cli
from spark_pulse.cli import main
from spark_pulse.tools.oci_registry import (
    CollectionInfo,
    UpdateInfo,
)

OCI = "spark_pulse.tools.oci_registry"


@pytest.fixture
def runner():
    return CliRunner()


def _collection(name="spark-recipes", version="1.0.0", **kw):
    fields = {
        "name": name,
        "version": version,
        "description": "Spark Pulse recipe collection",
        "vendor": "Kharkevich Engineering Lab",
        "license": "MIT",
        "recipe_count": 5,
        "digest": "sha256:abc123",
        "registry": "ghcr.io/example/recipes",
    }
    fields.update(kw)
    return CollectionInfo(**fields)


# ── start ────────────────────────────────────────────────────────────────────


class TestStart:
    def test_dry_run_prints_the_command_and_does_not_exec(self, runner):
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(
                main, ["start", "--host", "127.0.0.1", "--port", "9101", "--dry-run"]
            )
        assert result.exit_code == 0
        assert (
            "Would run: uvicorn spark_pulse.app:app --host 127.0.0.1 "
            "--port 9101 --workers 1" in result.output
        )
        execv.assert_not_called()

    def test_execs_uvicorn_with_the_requested_bind_and_workers(self, runner):
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(
                main,
                [
                    "start",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "9999",
                    "--workers",
                    "1",
                ],
            )
        assert result.exit_code == 0
        assert execv.call_args == call(
            sys.executable,
            [
                sys.executable,
                "-m",
                "uvicorn",
                "spark_pulse.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                "9999",
                "--workers",
                "1",
            ],
        )

    def test_refuses_more_than_one_worker(self, runner):
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(main, ["start", "--workers", "2"])
        assert result.exit_code == 2
        assert "--workers must be 1" in result.output
        execv.assert_not_called()

    def test_refuses_agent_auto_in_ha_mode(self, runner, monkeypatch, tmp_path):
        monkeypatch.setattr("spark_pulse.cluster.ha_mode", lambda: True)
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "auto")
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(main, ["start", "--dry-run"])
        assert result.exit_code == 2
        assert "loopback agent" in result.output
        execv.assert_not_called()

    def test_refuses_an_http_advertise_url_in_ha_mode(self, runner, monkeypatch):
        monkeypatch.setattr("spark_pulse.cluster.ha_mode", lambda: True)
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "http://cp-a:8100")
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(main, ["start", "--dry-run"])
        assert result.exit_code == 2
        assert "must be https://" in result.output
        execv.assert_not_called()

    def test_refuses_an_empty_advertise_url_in_ha_mode(self, runner, monkeypatch):
        monkeypatch.setattr("spark_pulse.cluster.ha_mode", lambda: True)
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        monkeypatch.delenv("SPARK_PULSE_ADVERTISE_URL", raising=False)
        result = runner.invoke(main, ["start", "--dry-run"])
        assert result.exit_code == 2
        assert "advertise_url is empty" in result.output

    @pytest.mark.parametrize("workers", ["0", "2", "-1"])
    def test_refuses_any_worker_count_but_one(self, runner, workers):
        result = runner.invoke(main, ["start", "--workers", workers, "--dry-run"])
        assert result.exit_code == 2

    def test_accepts_an_https_advertise_url_in_ha_mode(self, runner, monkeypatch):
        monkeypatch.setattr("spark_pulse.cluster.ha_mode", lambda: True)
        monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://cp-a.example")
        result = runner.invoke(main, ["start", "--dry-run"])
        assert result.exit_code == 0

    def test_env_file_populates_the_environment_uvicorn_inherits(
        self, runner, tmp_path, monkeypatch
    ):
        env_file = tmp_path / "app.env"
        env_file.write_text(
            "# a comment\n"
            "\n"
            "WEBUI_PORT=8123\n"
            "NO_EQUALS_SIGN\n"
            "  PADDED = spaced value \n",
            encoding="utf-8",
        )
        fake_env = dict(os.environ)
        monkeypatch.setattr(cli.os, "environ", fake_env)

        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(
                main, ["start", "--env-file", str(env_file), "--dry-run"]
            )

        assert result.exit_code == 0
        assert fake_env["WEBUI_PORT"] == "8123"
        assert fake_env["PADDED"] == "spaced value"
        assert "NO_EQUALS_SIGN" not in fake_env
        execv.assert_not_called()

    def test_missing_env_file_warns_but_still_starts(self, runner, tmp_path):
        missing = tmp_path / "nope.env"
        with patch.object(cli.os, "execv") as execv:
            result = runner.invoke(
                main, ["start", "--env-file", str(missing), "--dry-run"]
            )
        assert result.exit_code == 0
        assert f"Warning: env file {missing} not found." in result.stderr
        assert "Would run: uvicorn" in result.stdout
        execv.assert_not_called()


# ── install / uninstall ──────────────────────────────────────────────────────


class TestInstall:
    def test_installs_and_starts_a_system_unit_by_default(self, runner):
        with patch.object(cli, "install_systemd") as install:
            result = runner.invoke(
                main,
                [
                    "install",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8123",
                    "--service-user",
                    "alice",
                ],
            )
        assert result.exit_code == 0
        assert install.call_args == call(
            host="127.0.0.1",
            port=8123,
            user="alice",
            start=True,
            scope="system",
            control_only=False,
        )
        assert f"Installed systemd service '{cli.SERVICE_NAME}'." in result.output
        assert "Service started." in result.output
        assert "loginctl" not in result.output

    def test_no_start_installs_without_starting_and_says_how_to_start(self, runner):
        with patch.object(cli, "install_systemd") as install:
            result = runner.invoke(main, ["install", "--no-start"])
        assert result.exit_code == 0
        assert install.call_args.kwargs["start"] is False
        assert "Run 'spark-pulse start-service' to start." in result.output
        assert "Service started." not in result.output

    def test_user_scope_installs_a_user_unit_and_mentions_linger(self, runner):
        with patch.object(cli, "install_systemd") as install:
            result = runner.invoke(main, ["install", "--user"])
        assert result.exit_code == 0
        assert install.call_args.kwargs["scope"] == "user"
        assert "loginctl enable-linger $USER" in result.output

    def test_permission_error_on_system_scope_asks_for_root(self, runner):
        with patch.object(cli, "install_systemd", side_effect=PermissionError):
            result = runner.invoke(main, ["install"])
        assert result.exit_code == 1
        assert "requires root/sudo privileges" in result.stderr

    def test_permission_error_on_user_scope_points_at_config_permissions(self, runner):
        with patch.object(cli, "install_systemd", side_effect=PermissionError):
            result = runner.invoke(main, ["install", "--user"])
        assert result.exit_code == 1
        assert "unable to write user systemd files" in result.stderr


class TestUninstall:
    def test_removes_the_system_unit(self, runner):
        with patch.object(cli, "uninstall_systemd") as uninstall:
            result = runner.invoke(main, ["uninstall"])
        assert result.exit_code == 0
        assert uninstall.call_args == call(scope="system")
        assert f"Removed systemd service '{cli.SERVICE_NAME}'." in result.output

    def test_user_flag_selects_the_user_scope(self, runner):
        with patch.object(cli, "uninstall_systemd") as uninstall:
            result = runner.invoke(main, ["uninstall", "--user"])
        assert result.exit_code == 0
        assert uninstall.call_args == call(scope="user")

    def test_permission_error_on_system_scope_asks_for_root(self, runner):
        with patch.object(cli, "uninstall_systemd", side_effect=PermissionError):
            result = runner.invoke(main, ["uninstall"])
        assert result.exit_code == 1
        assert "requires root/sudo privileges" in result.stderr

    def test_permission_error_on_user_scope_points_at_config_permissions(self, runner):
        with patch.object(cli, "uninstall_systemd", side_effect=PermissionError):
            result = runner.invoke(main, ["uninstall", "--user"])
        assert result.exit_code == 1
        assert "unable to remove user systemd files" in result.stderr


# ── status / start-service / stop-service ────────────────────────────────────


class TestStatus:
    @pytest.mark.parametrize(
        "state,expected",
        [
            ("active", "active (running)"),
            ("inactive", "inactive"),
            ("dead", "inactive"),
            ("not-installed", "not available (systemd required)"),
            ("unknown-to-us", "not installed"),
        ],
    )
    def test_reports_each_systemd_state_and_exits_zero(self, runner, state, expected):
        with patch.object(cli, "get_status", return_value=state) as get_status:
            result = runner.invoke(main, ["status"])
        assert result.exit_code == 0
        assert get_status.call_args == call(scope="system")
        assert result.output.strip() == f"{cli.SERVICE_NAME}: {expected}"

    def test_failed_state_exits_non_zero_on_stderr(self, runner):
        with patch.object(cli, "get_status", return_value="failed"):
            result = runner.invoke(main, ["status"])
        assert result.exit_code == 1
        assert f"{cli.SERVICE_NAME}: failed" in result.stderr

    def test_user_flag_queries_the_user_scope(self, runner):
        with patch.object(cli, "get_status", return_value="active") as get_status:
            result = runner.invoke(main, ["status", "--user"])
        assert result.exit_code == 0
        assert get_status.call_args == call(scope="user")


class TestServiceStartStop:
    @pytest.mark.parametrize("args,scope", [([], "system"), (["--user"], "user")])
    def test_start_service_delegates_with_the_right_scope(self, runner, args, scope):
        with patch.object(cli, "start_server") as start_server:
            result = runner.invoke(main, ["start-service", *args])
        assert result.exit_code == 0
        assert start_server.call_args == call(scope=scope)

    @pytest.mark.parametrize("args,scope", [([], "system"), (["--user"], "user")])
    def test_stop_service_delegates_with_the_right_scope(self, runner, args, scope):
        with patch.object(cli, "stop_server") as stop_server:
            result = runner.invoke(main, ["stop-service", *args])
        assert result.exit_code == 0
        assert stop_server.call_args == call(scope=scope)


# ── mcp ──────────────────────────────────────────────────────────────────────


def _fake_bridge(monkeypatch):
    fake = types.ModuleType("spark_pulse.mcp_server")
    fake.main = Mock()
    monkeypatch.setitem(sys.modules, "spark_pulse.mcp_server", fake)
    return fake


def test_mcp_bridges_to_this_machine(runner, monkeypatch):
    from spark_pulse.config import config

    fake = _fake_bridge(monkeypatch)
    monkeypatch.delenv("SPARK_PULSE_URL", raising=False)
    result = runner.invoke(main, ["mcp"])
    assert result.exit_code == 0
    fake.main.assert_called_once_with(f"http://127.0.0.1:{config.webui_port}")


def test_mcp_bridges_to_a_remote_control_plane(runner, monkeypatch):
    fake = _fake_bridge(monkeypatch)
    result = runner.invoke(
        main, ["mcp"], env={"SPARK_PULSE_URL": "http://spark-01:8100"}
    )
    assert result.exit_code == 0
    fake.main.assert_called_once_with("http://spark-01:8100")


# ── recipes validate (the empty-target case) ─────────────────────────────────


def test_recipes_validate_on_an_empty_directory_says_so(runner, tmp_path):
    result = runner.invoke(main, ["recipes", "validate", str(tmp_path)])
    assert result.exit_code == 0
    assert "No recipe files found." in result.output
    assert "0 valid, 0 invalid." in result.output


# ── recipes list ─────────────────────────────────────────────────────────────


class TestRecipesList:
    def test_empty_result_points_at_the_add_registry_command(self, runner):
        with patch(f"{OCI}.list_collections", return_value=[]):
            result = runner.invoke(main, ["recipes", "list"])
        assert result.exit_code == 0
        assert "No collections found." in result.output
        assert "spark-pulse oci add" in result.output

    def test_table_output_shows_every_collection_and_passes_the_filters(self, runner):
        collections = [
            _collection(),
            _collection(name="community", version="0.3.0", recipe_count=3),
        ]
        with patch(
            f"{OCI}.list_collections", return_value=collections
        ) as list_collections:
            result = runner.invoke(
                main, ["recipes", "list", "--registry", "ghcr", "--version", "1.0.0"]
            )
        assert result.exit_code == 0
        assert list_collections.call_args == call(registry_name="ghcr", version="1.0.0")
        assert "Collection" in result.output
        assert "spark-recipes" in result.output
        assert "community" in result.output
        assert "Kharkevich Enginee" in result.output  # vendor truncated to 18 chars

    def test_json_output_is_machine_readable(self, runner):
        with patch(f"{OCI}.list_collections", return_value=[_collection()]):
            result = runner.invoke(main, ["recipes", "list", "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload == [
            {
                "name": "spark-recipes",
                "version": "1.0.0",
                "description": "Spark Pulse recipe collection",
                "vendor": "Kharkevich Engineering Lab",
                "license": "MIT",
                "recipe_count": 5,
                "digest": "sha256:abc123",
                "registry": "ghcr.io/example/recipes",
            }
        ]

    def test_a_bad_registry_name_exits_one(self, runner):
        with patch(
            f"{OCI}.list_collections", side_effect=ValueError("no such registry")
        ):
            result = runner.invoke(main, ["recipes", "list", "--registry", "nope"])
        assert result.exit_code == 1
        assert "Error: no such registry" in result.stderr

    def test_a_transport_failure_exits_one(self, runner):
        with patch(
            f"{OCI}.list_collections", side_effect=RuntimeError("oras exploded")
        ):
            result = runner.invoke(main, ["recipes", "list"])
        assert result.exit_code == 1
        assert "Error listing collections: oras exploded" in result.stderr


# ── recipes install ──────────────────────────────────────────────────────────


class TestRecipesInstall:
    def test_installs_the_latest_version_by_default_and_lists_the_files(self, runner):
        with patch(
            f"{OCI}.install_collection", return_value=["a.yaml", "b.yaml"]
        ) as install:
            result = runner.invoke(main, ["recipes", "install", "spark-recipes"])
        assert result.exit_code == 0
        assert install.call_args == call(
            name="spark-recipes", version="latest", registry_name=None, dry_run=False
        )
        assert "Installed 2 recipe(s) from spark-recipes:" in result.output
        assert "a.yaml" in result.output and "b.yaml" in result.output

    def test_explicit_version_and_registry_are_forwarded(self, runner):
        with patch(f"{OCI}.install_collection", return_value=["a.yaml"]) as install:
            result = runner.invoke(
                main,
                ["recipes", "install", "c", "--version", "2.1.0", "--registry", "ghcr"],
            )
        assert result.exit_code == 0
        assert install.call_args.kwargs["version"] == "2.1.0"
        assert install.call_args.kwargs["registry_name"] == "ghcr"

    def test_dry_run_reports_intent_without_listing_files(self, runner):
        with patch(f"{OCI}.install_collection", return_value=[]) as install:
            result = runner.invoke(main, ["recipes", "install", "c", "--dry-run"])
        assert result.exit_code == 0
        assert install.call_args.kwargs["dry_run"] is True
        assert "DRY RUN: Would install collection 'c'" in result.output

    def test_an_empty_collection_says_nothing_was_found(self, runner):
        with patch(f"{OCI}.install_collection", return_value=[]):
            result = runner.invoke(main, ["recipes", "install", "empty-coll"])
        assert result.exit_code == 0
        assert "No recipes found in collection 'empty-coll'." in result.output

    def test_unknown_collection_exits_one(self, runner):
        with patch(f"{OCI}.install_collection", side_effect=ValueError("not found")):
            result = runner.invoke(main, ["recipes", "install", "ghost"])
        assert result.exit_code == 1
        assert "Error: not found" in result.stderr

    def test_transport_failure_exits_one(self, runner):
        with patch(f"{OCI}.install_collection", side_effect=OSError("disk full")):
            result = runner.invoke(main, ["recipes", "install", "c"])
        assert result.exit_code == 1
        assert "Error installing collection: disk full" in result.stderr


# ── recipes update ───────────────────────────────────────────────────────────


def _update(collection="spark-recipes", local_changes=False, **kw):
    fields = {
        "collection": collection,
        "current_version": "1.0.0",
        "latest_version": "1.1.0",
        "current_digest": "sha256:old",
        "latest_digest": "sha256:new",
        "local_changes": local_changes,
        "added_recipes": ["new.yaml"],
        "modified_recipes": ["changed.yaml"],
    }
    fields.update(kw)
    return UpdateInfo(**fields)


class TestRecipesUpdate:
    def test_no_updates_available(self, runner):
        with patch(f"{OCI}.check_updates", return_value=[]) as check:
            with patch(f"{OCI}.apply_updates") as apply:
                result = runner.invoke(main, ["recipes", "update", "--all"])
        assert result.exit_code == 0
        assert check.call_args == call(collection=None, registry=None)
        assert "No updates available." in result.output
        apply.assert_not_called()

    def test_check_failure_exits_one(self, runner):
        with patch(f"{OCI}.check_updates", side_effect=RuntimeError("registry down")):
            result = runner.invoke(main, ["recipes", "update"])
        assert result.exit_code == 1
        assert "Error checking updates: registry down" in result.stderr

    def test_dry_run_lists_the_diff_without_applying(self, runner):
        with patch(f"{OCI}.check_updates", return_value=[_update()]):
            with patch(f"{OCI}.apply_updates") as apply:
                result = runner.invoke(
                    main,
                    ["recipes", "update", "--collection", "spark-recipes", "--dry-run"],
                )
        assert result.exit_code == 0
        assert "spark-recipes: 1.0.0 → 1.1.0" in result.output
        assert "Added: new.yaml" in result.output
        assert "Modified: changed.yaml" in result.output
        apply.assert_not_called()

    def test_applies_updates_and_reports_each_result(self, runner):
        results = [
            {
                "success": True,
                "collection": "spark-recipes",
                "installed": ["a.yaml", "b.yaml"],
            },
            {"success": False, "collection": "other", "error": "digest mismatch"},
        ]
        with patch(f"{OCI}.check_updates", return_value=[_update(), _update("other")]):
            with patch(f"{OCI}.apply_updates", return_value=results) as apply:
                result = runner.invoke(
                    main, ["recipes", "update", "--registry", "ghcr"]
                )
        assert result.exit_code == 0
        assert apply.call_args == call(
            [
                {
                    "collection": "spark-recipes",
                    "target_version": "1.1.0",
                    "registry": "ghcr",
                },
                {"collection": "other", "target_version": "1.1.0", "registry": "ghcr"},
            ]
        )
        assert "✓ Updated spark-recipes: 2 recipes" in result.output
        assert "✗ Failed to update other: digest mismatch" in result.stderr

    def test_collections_with_local_changes_are_skipped(self, runner):
        with patch(f"{OCI}.check_updates", return_value=[_update(local_changes=True)]):
            with patch(f"{OCI}.apply_updates") as apply:
                result = runner.invoke(main, ["recipes", "update"])
        assert result.exit_code == 0
        assert "⚠ spark-recipes" in result.output
        assert "Skipping spark-recipes: local changes detected" in result.output
        assert "No updates to apply." in result.output
        apply.assert_not_called()

    def test_apply_failure_exits_one(self, runner):
        with patch(f"{OCI}.check_updates", return_value=[_update()]):
            with patch(f"{OCI}.apply_updates", side_effect=RuntimeError("boom")):
                result = runner.invoke(main, ["recipes", "update"])
        assert result.exit_code == 1
        assert "Error applying updates: boom" in result.stderr


# ── recipes auto-update ──────────────────────────────────────────────────────


class TestRecipesAutoUpdate:
    def test_enable_persists_through_config_update(self, runner):
        from spark_pulse.config import config

        with (
            patch(f"{OCI}.run_auto_update") as run,
            patch.object(config, "update") as update,
        ):
            result = runner.invoke(main, ["recipes", "auto-update", "--enable"])
        assert result.exit_code == 0
        assert "Auto-update enabled." in result.output
        assert "needs a restart" in result.output
        update.assert_called_once_with(oci_auto_update_enabled=True)
        run.assert_not_called()

    def test_disable_persists_through_config_update(self, runner):
        from spark_pulse.config import config

        with (
            patch(f"{OCI}.run_auto_update") as run,
            patch.object(config, "update") as update,
        ):
            result = runner.invoke(main, ["recipes", "auto-update", "--disable"])
        assert result.exit_code == 0
        assert "Auto-update disabled." in result.output
        update.assert_called_once_with(oci_auto_update_enabled=False)
        run.assert_not_called()

    def test_enable_survives_a_reload_of_the_settings(self, runner):
        from spark_pulse.config import config

        result = runner.invoke(main, ["recipes", "auto-update", "--enable"])
        assert result.exit_code == 0
        config._data = {}
        config._load()
        assert config.oci_auto_update_enabled is True

    def test_a_switch_the_environment_decides_is_refused(self, runner, monkeypatch):
        from spark_pulse.config import config

        monkeypatch.setenv("OCI_AUTO_UPDATE_ENABLED", "false")
        with patch.object(config, "update") as update:
            result = runner.invoke(main, ["recipes", "auto-update", "--enable"])
        assert result.exit_code == 1
        assert "OCI_AUTO_UPDATE_ENABLED is set" in result.output
        update.assert_not_called()

    def test_schedule_is_gone(self, runner):
        result = runner.invoke(main, ["recipes", "auto-update", "--schedule", "x"])
        assert result.exit_code != 0

    def test_dry_run_passes_through_and_says_nothing_changed(self, runner):
        payload = {
            "log": ["pack: 1.0 -> 2.0"],
            "updated": 0,
            "dry_run": True,
            "would_update": 1,
        }
        with patch(f"{OCI}.run_auto_update", return_value=payload) as run:
            result = runner.invoke(main, ["recipes", "auto-update", "--dry-run"])
        assert result.exit_code == 0
        run.assert_called_once_with(dry_run=True)
        assert "1 collection(s) would be updated; nothing changed." in result.output

    def test_dry_run_with_enable_is_refused(self, runner):
        result = runner.invoke(
            main, ["recipes", "auto-update", "--dry-run", "--enable"]
        )
        assert result.exit_code == 2

    def test_enable_and_disable_together_are_refused(self, runner):
        result = runner.invoke(
            main, ["recipes", "auto-update", "--enable", "--disable"]
        )
        assert result.exit_code == 2

    def test_a_skipped_run_reports_the_reason(self, runner):
        with patch(
            f"{OCI}.run_auto_update",
            return_value={"skipped": True, "reason": "disabled"},
        ):
            result = runner.invoke(main, ["recipes", "auto-update"])
        assert result.exit_code == 0
        assert "Auto-update skipped: disabled" in result.output

    def test_a_run_prints_the_log_and_the_count(self, runner):
        payload = {
            "log": ["checking spark-recipes", "updated spark-recipes"],
            "updated": 2,
        }
        with patch(f"{OCI}.run_auto_update", return_value=payload) as run:
            result = runner.invoke(main, ["recipes", "auto-update"])
        assert result.exit_code == 0
        run.assert_called_once_with(dry_run=False)
        assert "checking spark-recipes" in result.output
        assert "2 recipe(s) updated." in result.output

    def test_a_run_with_nothing_to_do_says_so(self, runner):
        with patch(f"{OCI}.run_auto_update", return_value={"log": [], "updated": 0}):
            result = runner.invoke(main, ["recipes", "auto-update"])
        assert result.exit_code == 0
        assert "No recipes updated." in result.output


# ── oci registry management ──────────────────────────────────────────────────


class TestOciRegistries:
    def test_add_registry_forwards_a_complete_record(self, runner):
        added = {"name": "mine", "url": "registry.example.com/recipes"}
        with patch(f"{OCI}.add_registry", return_value=added) as add:
            result = runner.invoke(
                main,
                [
                    "oci",
                    "add-registry",
                    "mine",
                    "registry.example.com/recipes",
                    "--default",
                ],
            )
        assert result.exit_code == 0
        assert add.call_args == call(
            {
                "name": "mine",
                "url": "registry.example.com/recipes",
                "enabled": True,
                "default": True,
                "auth": {},
            }
        )
        assert "Added registry 'mine' (registry.example.com/recipes)." in result.output

    def test_add_registry_without_default_flag(self, runner):
        with patch(
            f"{OCI}.add_registry", return_value={"name": "m", "url": "u"}
        ) as add:
            result = runner.invoke(main, ["oci", "add-registry", "m", "u"])
        assert result.exit_code == 0
        assert add.call_args[0][0]["default"] is False

    def test_add_registry_failure_exits_one(self, runner):
        with patch(f"{OCI}.add_registry", side_effect=ValueError("duplicate name")):
            result = runner.invoke(main, ["oci", "add-registry", "m", "u"])
        assert result.exit_code == 1
        assert "Error: duplicate name" in result.stderr

    def test_list_registries_when_none_configured(self, runner):
        with patch(f"{OCI}.list_registries", return_value=[]):
            result = runner.invoke(main, ["oci", "list-registries"])
        assert result.exit_code == 0
        assert "No registries configured." in result.output

    def test_list_registries_renders_flags_as_yes_no(self, runner):
        regs = [
            {
                "name": "spark-official",
                "url": "ghcr.io/example/recipes",
                "enabled": True,
                "default": True,
                "connected": True,
            },
            {"name": "offline", "enabled": False, "default": False, "connected": False},
        ]
        with patch(f"{OCI}.list_registries", return_value=regs):
            result = runner.invoke(main, ["oci", "list-registries"])
        assert result.exit_code == 0
        lines = result.output.splitlines()
        assert lines[0].startswith("Name")
        official = next(line for line in lines if line.startswith("spark-official"))
        assert official.split() == [
            "spark-official",
            "ghcr.io/example/recipes",
            "yes",
            "yes",
            "yes",
        ]
        offline = next(line for line in lines if line.startswith("offline"))
        assert offline.split() == ["offline", "no", "no", "no"]

    def test_remove_registry_reports_success(self, runner):
        with patch(f"{OCI}.remove_registry", return_value=True) as remove:
            result = runner.invoke(main, ["oci", "remove-registry", "mine"])
        assert result.exit_code == 0
        assert remove.call_args == call("mine")
        assert "Removed registry 'mine'." in result.output

    def test_remove_unknown_registry_exits_one(self, runner):
        with patch(f"{OCI}.remove_registry", return_value=False):
            result = runner.invoke(main, ["oci", "remove-registry", "ghost"])
        assert result.exit_code == 1
        assert "Registry 'ghost' not found." in result.stderr


# ── install-helper (#250, #361) ──────────────────────────────────────────────


class TestInstallHelper:
    """Hermetic: the agent binary is not run. ``subprocess.run`` stands for it
    and prints the JSON the real one would; the command's job is what it hands
    the agent and what it makes of the answer."""

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        import dataclasses
        import hashlib
        import json
        import subprocess
        from pathlib import Path

        from spark_pulse.agent import bundle as bundle_module
        from spark_pulse.agent import helper_agent

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        binary = tmp_path / "helper"
        binary.write_bytes(b"fake helper")
        shipped = bundle_module.AgentBundle(
            version="1.0.0",
            digest="d" * 64,
            data=b"the bundle's bytes",
            target="aarch64-unknown-linux-musl",
        )
        monkeypatch.setattr(bundle_module, "build_bundle", lambda **kw: shipped)
        monkeypatch.setattr(bundle_module, "bundle_binary", lambda _b: b"agent bytes")
        monkeypatch.setattr(bundle_module, "helper_binary", lambda _t: binary)
        monkeypatch.setattr(helper_agent, "control_agent_user", lambda *a: "")

        state = types.SimpleNamespace(
            reply={
                "ok": True,
                "status": "dry_run",
                "action": "install",
                "reasons": ["the helper is not installed"],
                "version": "2.9.1",
                "sha256": "ab" * 32,
                "steps": [],
                "dry_run": True,
            },
            raw=None,
            calls=[],
            seen={},
            fail=None,
            unit_user="",
            digest=hashlib.sha256(shipped.data).hexdigest(),
            dataclasses=dataclasses,
        )

        def fake_run(argv, **kwargs):
            state.calls.append(list(argv))
            if state.fail:
                raise state.fail
            # What the installer would find on disk when it starts.
            files = {
                "installer": Path(argv[0]),
                "bundle": Path(argv[argv.index("--bundle") + 1]),
            }
            state.seen = {
                name: (path.read_bytes(), path.stat().st_mode & 0o777)
                for name, path in files.items()
            }
            state.dirs = {p.parent for p in files.values()}
            out = state.raw if state.raw is not None else json.dumps(state.reply)
            return Mock(
                returncode=0 if state.reply.get("ok") else 1, stdout=out, stderr=""
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        return types.SimpleNamespace(binary=binary, state=state, home=tmp_path)

    def invoke(self, runner, env, *args):
        return runner.invoke(
            main,
            [
                "install-helper",
                "--agent-user",
                "root",
                "--binary",
                str(env.binary),
                *args,
            ],
        )

    def applied(self, env, **reply):
        env.state.reply = {
            "ok": True,
            "status": "installed",
            "version": "2.9.1",
            "sha256": "ab" * 32,
            "steps": ["install the helper binary"],
            "dry_run": False,
            **reply,
        }

    def test_print_mode_says_what_would_change_and_the_one_command(self, runner, env):
        result = self.invoke(runner, env)
        assert result.exit_code == 0, result.output
        assert "Would install the helper 2.9.1" in result.output
        assert "the helper is not installed" in result.output
        command = next(line for line in result.output.splitlines() if "--apply" in line)
        assert command.strip().startswith("spark-pulse install-helper --apply")
        assert "--agent-user root" in command and f"--binary {env.binary}" in command
        (argv,) = env.state.calls
        assert "--dry-run" in argv, "print mode asks for a decision and nothing else"
        assert argv[1] == "install-helper" and "--json" in argv

    def test_the_installer_is_handed_the_bundle_and_the_digest_it_is_held_to(
        self, runner, env
    ):
        result = self.invoke(runner, env)
        assert result.exit_code == 0, result.output
        (argv,) = env.state.calls
        assert argv[argv.index("--bundle-sha256") + 1] == env.state.digest
        data, mode = env.state.seen["bundle"]
        assert data == b"the bundle's bytes" and mode == 0o600
        data, mode = env.state.seen["installer"]
        assert data == b"agent bytes" and mode == 0o700

    def test_the_staging_directory_is_private_and_gone_afterwards(self, runner, env):
        self.invoke(runner, env)
        (directory,) = env.state.dirs
        assert not directory.exists(), "the agent binary and bundle are removed"
        assert directory.parent == env.home / ".cache" / "spark-pulse"

    def test_print_mode_reports_unchanged_when_installed_and_healthy(self, runner, env):
        env.state.reply.update(action="unchanged", reasons=[])
        result = self.invoke(runner, env)
        assert result.exit_code == 0, result.output
        assert "Nothing to do" in result.output

    def test_print_mode_makes_the_same_downgrade_decision_as_apply(self, runner, env):
        env.state.reply = {
            "ok": False,
            "status": "skipped",
            "refused": "downgrade",
            "reason": "the installed helper (999.0.0) is newer than 2.9.1; "
            "`--force` replaces it",
            "version": "2.9.1",
            "sha256": "ab" * 32,
            "dry_run": True,
        }
        printed = self.invoke(runner, env)
        applied = self.invoke(runner, env, "--apply")
        assert printed.exit_code == applied.exit_code == 1
        assert "newer" in printed.stderr and "newer" in applied.stderr

    def test_force_is_passed_on_and_is_in_the_command_print_mode_gives(
        self, runner, env
    ):
        result = self.invoke(runner, env, "--force")
        assert result.exit_code == 0, result.output
        assert "--force" in env.state.calls[0]
        assert "--force" in next(
            line for line in result.output.splitlines() if "--apply" in line
        )

    def test_apply_has_the_agent_do_it_and_says_so(self, runner, env):
        self.applied(env)
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 0, result.output
        (argv,) = env.state.calls
        assert "--dry-run" not in argv
        assert "Installed the helper (abababababab)" in result.output

    def test_an_unchanged_helper_is_said_to_be_current(self, runner, env):
        self.applied(env, status="unchanged")
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 0
        assert "already installed and current" in result.output

    def test_a_concession_the_install_made_is_said(self, runner, env):
        self.applied(
            env,
            note="downgrade check skipped: no recorded version on the node",
            notices=["helper updates are unsigned until release signing lands"],
        )
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 0, result.output
        assert "downgrade check skipped: no recorded version" in result.output
        assert "unsigned until release signing lands" in result.output

    def test_a_failed_install_is_an_error_line_and_exit_one(self, runner, env):
        env.state.reply = {
            "ok": False,
            "status": "failed",
            "reason": "spark-pulse-actions.service (refused) did not answer a hello",
            "dry_run": False,
            "refused": None,
        }
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 1
        assert "the install stopped" in result.stderr
        assert "did not answer a hello" in result.stderr

    def test_an_installer_that_printed_nothing_is_an_error_not_a_traceback(
        self, runner, env
    ):
        env.state.raw = "not json at all"
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 1
        assert "printed no report" in result.stderr

    def test_a_command_that_cannot_run_is_an_error_line(self, runner, env):
        env.state.fail = OSError("exec format error")
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 1
        assert "exec format error" in result.stderr

    def test_the_default_agent_user_is_the_one_the_unit_runs_as(
        self, runner, env, monkeypatch
    ):
        import pwd

        from spark_pulse.agent import helper_agent

        other = next(a.pw_name for a in pwd.getpwall() if a.pw_uid != 0)
        monkeypatch.setattr(helper_agent, "control_agent_user", lambda *a: other)
        result = runner.invoke(main, ["install-helper", "--binary", str(env.binary)])
        assert result.exit_code == 0, result.output
        assert f"--agent-user {other}" in result.output
        assert env.state.calls[0][env.state.calls[0].index("--agent-user") + 1] == other
        assert "Warning" not in result.stderr

    def test_a_different_account_than_the_units_warns(self, runner, env, monkeypatch):
        import pwd

        from spark_pulse.agent import helper_agent

        other = next(a.pw_name for a in pwd.getpwall() if a.pw_name not in ("root", ""))
        monkeypatch.setattr(helper_agent, "control_agent_user", lambda *a: "root")
        result = runner.invoke(
            main,
            ["install-helper", "--agent-user", other, "--binary", str(env.binary)],
        )
        assert "agent runs as 'root'" in result.stderr

    def test_root_is_not_the_agent_unless_named(self, runner, env, monkeypatch):
        monkeypatch.setattr(os, "getuid", lambda: 0)
        monkeypatch.delenv("SUDO_USER", raising=False)
        result = runner.invoke(main, ["install-helper", "--binary", str(env.binary)])
        assert result.exit_code == 1
        assert "root" in result.stderr
        assert env.state.calls == []

    def test_print_mode_repeats_the_unsigned_updates_notice(self, runner, env):
        env.state.reply["notices"] = ["helper updates are unsigned until signing"]
        result = self.invoke(runner, env)
        assert result.exit_code == 0, result.output
        assert "Note: helper updates are unsigned until signing" in result.output

    def test_an_unknown_machine_is_refused_even_with_a_binary(
        self, runner, env, monkeypatch
    ):
        from spark_pulse.agent import bundle as bundle_module

        monkeypatch.setattr(bundle_module, "target_for_machine", lambda *_: None)
        result = self.invoke(runner, env)
        assert result.exit_code == 1
        assert "ships no agent for" in result.stderr
        assert env.state.calls == []

    def test_a_package_with_no_helper_for_this_machine_says_so(
        self, runner, env, monkeypatch
    ):
        from spark_pulse.agent import bundle as bundle_module

        monkeypatch.setattr(bundle_module, "helper_binary", lambda _t: None)
        result = runner.invoke(main, ["install-helper", "--agent-user", "root"])
        assert result.exit_code == 1
        assert "ships no helper" in result.stderr
        assert env.state.calls == []


class TestInstallHelperSudoPassword:
    """#509: the sudo password reaches the agent on its stdin and nowhere else.
    The agent here is a real executable that records its argv and stdin and
    answers the way the real installer does."""

    PASSWORD = "hunter2 with spaces"

    FAKE_AGENT = """#!{python}
import json, os, sys
argv = sys.argv[1:]
got = sys.stdin.readline() if "--sudo-password-stdin" in argv else None
with open(os.environ["FAKE_AGENT_RECORD"], "w") as f:
    json.dump({{"argv": argv, "stdin": got}}, f)
if got:
    report = {{"ok": True, "status": "installed", "version": "2.9.1",
              "sha256": "ab" * 32, "steps": [], "dry_run": False}}
else:
    report = {{"ok": False, "status": "skipped", "reason": "the helper needs "
              "root, and sudo needs a password and there is no terminal to ask on"}}
print(json.dumps(report))
sys.exit(0 if report["ok"] else 1)
"""

    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        from pathlib import Path

        from spark_pulse.agent import bundle as bundle_module
        from spark_pulse.agent import helper_agent

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        record = tmp_path / "record.json"
        monkeypatch.setenv("FAKE_AGENT_RECORD", str(record))
        binary = tmp_path / "helper"
        binary.write_bytes(b"fake helper")
        shipped = bundle_module.AgentBundle(
            version="1.0.0",
            digest="d" * 64,
            data=b"the bundle's bytes",
            target="aarch64-unknown-linux-musl",
        )
        agent = self.FAKE_AGENT.format(python=sys.executable).encode()
        monkeypatch.setattr(bundle_module, "build_bundle", lambda **kw: shipped)
        monkeypatch.setattr(bundle_module, "bundle_binary", lambda _b: agent)
        monkeypatch.setattr(bundle_module, "helper_binary", lambda _t: binary)
        monkeypatch.setattr(
            bundle_module, "target_for_machine", lambda *_: shipped.target
        )
        monkeypatch.setattr(helper_agent, "control_agent_user", lambda *a: "")
        return types.SimpleNamespace(binary=binary, record=record, home=tmp_path)

    def invoke(self, runner, env, *args, input=None):
        return runner.invoke(
            main,
            ["install-helper", "--agent-user", "root", "--binary", str(env.binary)]
            + list(args),
            input=input,
        )

    def test_the_password_reaches_the_agent_on_stdin_and_never_on_argv(
        self, runner, env
    ):
        result = self.invoke(
            runner,
            env,
            "--apply",
            "--sudo-password-stdin",
            input=self.PASSWORD + "\nnot read\n",
        )
        assert result.exit_code == 0, result.output
        assert "Installed the helper" in result.output
        seen = json.loads(env.record.read_text())
        assert seen["stdin"] == self.PASSWORD + "\n", "one line, passed through"
        assert "--sudo-password-stdin" in seen["argv"]
        assert not any("hunter2" in arg for arg in seen["argv"])
        assert "hunter2" not in result.output
        leftovers = [
            p
            for p in (env.home / ".cache").rglob("*")
            if p.is_file() and b"hunter2" in p.read_bytes()
        ]
        assert leftovers == [], "the password is never written to a file"

    @pytest.mark.parametrize("tty", [True, False])
    def test_a_terminal_is_asked_without_echo_and_a_pipe_is_read(
        self, monkeypatch, tty
    ):
        import getpass
        import io

        class Stdin(io.StringIO):
            def isatty(self):
                return tty

        asked = []
        monkeypatch.setattr(
            getpass, "getpass", lambda prompt="": asked.append(prompt) or "typed"
        )
        monkeypatch.setattr(sys, "stdin", Stdin("piped\r\nsecond\n"))
        assert cli._read_sudo_password() == ("typed" if tty else "piped")
        assert bool(asked) is tty

    def test_without_a_terminal_the_error_names_the_flag(self, runner, env):
        result = self.invoke(runner, env, "--apply")
        assert result.exit_code == 1
        assert "no terminal to ask on" in result.stderr
        assert "--sudo-password-stdin" in result.stderr
        seen = json.loads(env.record.read_text())
        assert "--sudo-password-stdin" not in seen["argv"]

    def test_an_empty_password_is_refused_before_the_agent_runs(self, runner, env):
        result = self.invoke(
            runner, env, "--apply", "--sudo-password-stdin", input="\n"
        )
        assert result.exit_code == 1
        assert "no sudo password was given" in result.stderr
        assert not env.record.exists()

    def test_print_mode_reads_no_password_and_keeps_the_flag_in_its_command(
        self, runner, env, monkeypatch
    ):
        from spark_pulse.agent import helper_agent

        dry = {
            "ok": True,
            "status": "dry_run",
            "action": "install",
            "reasons": ["the helper is not installed"],
            "version": "2.9.1",
            "sha256": "ab" * 32,
        }
        monkeypatch.setattr(helper_agent, "parse_report", lambda _t: dry)
        result = self.invoke(runner, env, "--sudo-password-stdin", input="secret\n")
        assert result.exit_code == 0, result.output
        command = next(line for line in result.output.splitlines() if "--apply" in line)
        assert "--sudo-password-stdin" in command
        seen = json.loads(env.record.read_text())
        assert "--sudo-password-stdin" not in seen["argv"] and seen["stdin"] is None


def test_install_argv_asks_for_the_password_on_stdin_only_by_flag():
    from spark_pulse.agent import helper_agent

    kw = dict(agent_user="alex", bundle="/b.tgz", bundle_sha256="0" * 64)
    assert "--sudo-password-stdin" not in helper_agent.install_argv("/a", **kw)
    assert helper_agent.install_argv("/a", sudo_password_stdin=True, **kw)[-1] == (
        "--sudo-password-stdin"
    )


class TestControlOnlyFlag:
    def test_dry_run_prints_the_env_var(self, runner):
        result = runner.invoke(main, ["start", "--control-only", "--dry-run"])
        assert result.exit_code == 0
        assert "SPARK_PULSE_CONTROL_AGENT=off uvicorn" in result.output

    def test_install_passes_it_to_the_unit(self, runner):
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(cli.config, "update"),
            patch.object(cli, "persist_control_only"),
            patch.object(cli, "read_control_only", return_value=False),
        ):
            result = runner.invoke(main, ["install", "--control-only"])
        assert result.exit_code == 0
        assert install.call_args.kwargs["control_only"] is True


# ── cluster ─────────────────────────────────────────────────────────────────


def test_cluster_key_generate_writes_a_private_key_and_refuses_to_overwrite(
    runner, tmp_path
):
    path = tmp_path / "k" / "cluster.key"
    result = runner.invoke(main, ["cluster", "key", "generate", "--file", str(path)])
    assert result.exit_code == 0, result.output
    assert str(path) in result.output
    assert path.stat().st_mode & 0o777 == 0o600
    again = runner.invoke(main, ["cluster", "key", "generate", "--file", str(path)])
    assert again.exit_code == 1
    assert "exists" in again.output
    forced = runner.invoke(
        main, ["cluster", "key", "generate", "--file", str(path), "--force"]
    )
    assert forced.exit_code == 0


def test_cluster_adopt_ca_imports_once(runner, tmp_path, monkeypatch):
    from spark_pulse import cluster
    from spark_pulse.agent import identity as ident

    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    ident.CertificateAuthority.load_or_create(tmp_path / "agent" / "ca")
    args = ["cluster", "adopt-ca", "--directory", str(tmp_path / "agent")]
    from spark_pulse import app

    monkeypatch.setattr(app, "agent_state_dir", lambda: tmp_path / "agent")
    first = runner.invoke(main, args)
    assert first.exit_code == 0, first.output
    assert "Adopted" in first.output
    second = runner.invoke(main, args)
    assert second.exit_code == 0
    assert "already adopted" in second.output


def test_cluster_adopt_ca_needs_a_key_and_a_ca(runner, tmp_path, monkeypatch):
    from spark_pulse import cluster

    monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV, raising=False)
    result = runner.invoke(main, ["cluster", "adopt-ca", "--directory", str(tmp_path)])
    assert result.exit_code == 1
    assert cluster.CLUSTER_KEY_FILE_ENV in result.output
    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    result = runner.invoke(
        main, ["cluster", "adopt-ca", "--directory", str(tmp_path / "none")]
    )
    assert result.exit_code == 1
    assert "no CA" in result.output


def test_cluster_adopt_ca_refuses_outside_ha_mode_and_names_the_database(
    runner, tmp_path, monkeypatch
):
    from spark_pulse import cluster
    from spark_pulse.agent import ca_store
    from spark_pulse.agent import identity as ident

    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    ident.CertificateAuthority.load_or_create(tmp_path / "agent" / "ca")
    monkeypatch.setattr("spark_pulse.db.database_url", lambda: "sqlite:////tmp/x.db")
    result = runner.invoke(
        main, ["cluster", "adopt-ca", "--directory", str(tmp_path / "agent")]
    )
    assert result.exit_code == 1
    assert "not a PostgreSQL database" in result.output
    assert "sqlite" in result.output
    assert ca_store.CaRow.__tablename__  # nothing was written (below)
    from spark_pulse import db

    with db.session_scope() as session:
        assert session.query(ca_store.CaRow).count() == 0


def test_cluster_adopt_ca_defaults_to_the_control_planes_own_directory(
    runner, tmp_path, monkeypatch
):
    from spark_pulse import app, cluster
    from spark_pulse.agent import identity as ident

    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    monkeypatch.setattr(app, "agent_state_dir", lambda: tmp_path / "own")
    ident.CertificateAuthority.load_or_create(tmp_path / "own" / "ca")
    result = runner.invoke(main, ["cluster", "adopt-ca"])
    assert result.exit_code == 0, result.output
    assert "Adopted" in result.output


# ── node join-token ──────────────────────────────────────────────────────────


class TestNodeJoinToken:
    def _response(self, status=200, payload=None):
        response = Mock()
        response.status_code = status
        response.json.return_value = payload or {}
        response.text = str(payload)
        return response

    def test_it_posts_the_request_and_prints_the_command(self, runner):
        payload = {
            "command": "curl -fsSL http://h/agent/bin?platform=$T -o spark-pulse-agent && ./spark-pulse-agent install",
            "token": "sp-join-v1.PIN.SECRET",
            "expires_at": "2026-12-07T10:00:00+00:00",
            "preapproved": False,
            "warning": None,
        }
        with patch("httpx.post", return_value=self._response(200, payload)) as post:
            result = runner.invoke(
                main,
                [
                    "node",
                    "join-token",
                    "--name",
                    "lab-1",
                    "--ttl",
                    "300",
                    "--url",
                    "http://cp:8100",
                ],
            )
        assert result.exit_code == 0, result.output
        post.assert_called_once()
        assert (
            "sp-join-v1.PIN.SECRET" in result.output
        )  # printed apart from the command
        assert post.call_args.args[0] == "http://cp:8100/api/nodes/join-tokens"
        assert post.call_args.kwargs["json"] == {
            "name": "lab-1",
            "ttl_seconds": 300,
            "preapproved": False,
            "sudoers": True,
            "helper": False,
            "boot": False,
        }
        assert payload["command"] in result.output
        assert "waits for you to admit" in result.output

    def test_the_sudoers_and_helper_flags_are_sent(self, runner):
        payload = {
            "command": "x",
            "token": "sp-join-v1.PIN.SECRET",
            "expires_at": "2026-12-07T10:00:00+00:00",
            "preapproved": False,
            "warning": None,
        }
        with patch("httpx.post", return_value=self._response(200, payload)) as post:
            result = runner.invoke(
                main,
                ["node", "join-token", "--name", "n", "--no-sudoers", "--helper"],
            )
        assert result.exit_code == 0, result.output
        body = post.call_args.kwargs["json"]
        assert (body["sudoers"], body["helper"]) == (False, True)

    def test_preapproved_is_said(self, runner):
        payload = {
            "command": "sh f",
            "token": "sp-join-v1.PIN.SECRET",
            "expires_at": "x",
            "preapproved": True,
            "warning": "the certificate does not cover it",
        }
        with patch("httpx.post", return_value=self._response(200, payload)):
            result = runner.invoke(
                main, ["node", "join-token", "--name", "n", "--preapproved"]
            )
        assert result.exit_code == 0
        assert "preapproved" in result.output
        assert "does not cover it" in result.output

    def test_a_refusal_is_reported_and_exits_non_zero(self, runner):
        with patch(
            "httpx.post",
            return_value=self._response(400, {"detail": "name the node"}),
        ):
            result = runner.invoke(main, ["node", "join-token", "--name", "n"])
        assert result.exit_code == 1
        assert "name the node" in result.output

    def test_a_control_plane_that_wants_sign_in_says_where_to_mint(self, runner):
        with patch("httpx.post", return_value=self._response(401, {})):
            result = runner.invoke(main, ["node", "join-token", "--name", "n"])
        assert result.exit_code == 1
        assert "sign-in" in result.output

    def test_an_unreachable_control_plane_is_an_error_not_a_traceback(self, runner):
        import httpx

        with patch("httpx.post", side_effect=httpx.ConnectError("refused")):
            result = runner.invoke(main, ["node", "join-token", "--name", "n"])
        assert result.exit_code == 1
        assert "could not reach" in result.output

    def test_a_name_is_required(self, runner):
        assert runner.invoke(main, ["node", "join-token"]).exit_code == 2


class TestInstallRoles:
    def _control(self, *extra):
        return ["install", "--role", "control", "--no-start", *extra]

    def _run(self, runner, args):
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(cli, "persist_control_only"),
            patch.object(cli, "read_control_only", return_value=False),
        ):
            result = runner.invoke(main, args)
        return result, install

    def test_control_is_control_only_and_records_the_role(self, runner):
        result, install = self._run(runner, self._control())
        assert result.exit_code == 0, result.output
        assert install.call_args.kwargs["control_only"] is True
        assert install.call_args.kwargs["env_extra"] == {"SPARK_PULSE_ROLE": "control"}

    def test_replica_options_reach_the_env_file(self, runner, tmp_path):
        key = tmp_path / "cluster.key"
        result, install = self._run(
            runner,
            self._control(
                "--replica",
                "--database-url",
                "postgresql+psycopg://u:p@db/sp",
                "--cluster-key-file",
                str(key),
                "--advertise-url",
                "https://a.example",
            ),
        )
        assert result.exit_code == 0, result.output
        assert install.call_args.kwargs["env_extra"] == {
            "SPARK_PULSE_ROLE": "control",
            "SPARK_PULSE_DATABASE_URL": "postgresql+psycopg://u:p@db/sp",
            "SPARK_PULSE_CLUSTER_KEY_FILE": str(key),
            "SPARK_PULSE_ADVERTISE_URL": "https://a.example",
            "SPARK_PULSE_REPLICA": "1",
        }

    def test_a_replica_needs_all_three_options(self, runner):
        result, install = self._run(runner, self._control("--replica"))
        assert result.exit_code == 2
        assert "--database-url" in result.output
        install.assert_not_called()

    def test_advertise_url_must_be_https(self, runner):
        result, _ = self._run(runner, self._control("--advertise-url", "http://a"))
        assert result.exit_code == 2

    def test_control_options_need_the_control_role(self, runner):
        result, install = self._run(runner, ["install", "--database-url", "x"])
        assert result.exit_code == 2
        assert "need --role control" in result.output
        install.assert_not_called()

    def test_role_contradicting_a_flag_is_refused(self, runner):
        result, _ = self._run(runner, ["install", "--role", "both", "--control-only"])
        assert result.exit_code == 2

    def test_agent_options_need_the_agent_role(self, runner):
        result, _ = self._run(runner, ["install", "--join", "http://c:8100"])
        assert result.exit_code == 2

    def test_agent_role_refuses_without_a_token(self, runner, monkeypatch):
        monkeypatch.delenv("SPARK_PULSE_JOIN_TOKEN", raising=False)
        result, install = self._run(runner, ["install", "--role", "agent"])
        assert result.exit_code == 2
        assert "join token" in result.output
        install.assert_not_called()

    def test_agent_role_refuses_a_token_argument(self, runner):
        result, _ = self._run(runner, ["install", "--role", "agent", "--token", "x"])
        assert result.exit_code == 2
        assert "visible in ps" in result.output

    def test_agent_role_needs_the_enrolment_arguments(self, runner, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_JOIN_TOKEN", "t")
        result, _ = self._run(runner, ["install", "--role", "agent"])
        assert result.exit_code == 2
        assert "--pin" in result.output

    def test_agent_role_runs_the_packaged_agents_own_install(
        self, runner, monkeypatch, tmp_path
    ):
        import os
        from types import SimpleNamespace

        from spark_pulse.agent import bundle

        binary = tmp_path / "agent"
        binary.write_bytes(b"x")
        monkeypatch.setenv("SPARK_PULSE_JOIN_TOKEN", "tok-secret")
        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        monkeypatch.setattr(bundle, "agent_binary", lambda _t: binary)
        monkeypatch.setattr(bundle, "target_for_machine", lambda *_: "t-musl")
        seen = []

        def fake_run(argv, **_):
            seen.append(argv)
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr("subprocess.run", fake_run)
        result, install = self._run(
            runner,
            [
                "install", "--role", "agent", "--join", "http://c:8100",
                "--control", "c:8101", "--enroll-target", "c:8102",
                "--pin", "P", "--bundle-sha256", "t=h", "--helper",
            ],
        )  # fmt: skip
        assert result.exit_code == 0, result.output
        argv = seen[0]
        assert argv[1:3] == ["install", "--join"] and "--helper" in argv
        assert "tok-secret" not in argv  # the token is never an argument
        install.assert_not_called()

    def test_status_reports_the_role(self, runner):
        with (
            patch.object(cli, "read_role", return_value="control"),
            patch.object(cli, "get_status", return_value="active"),
        ):
            result = runner.invoke(main, ["status"])
        assert "role: control" in result.output


class TestInstallRolesReinstall:
    def test_a_plain_reinstall_keeps_a_replicas_role_and_database(
        self, runner, monkeypatch, tmp_path
    ):
        from spark_pulse import service

        env = tmp_path / "e.env"
        env.write_text(
            "WEBUI_PORT=8100\nSPARK_PULSE_ROLE=control\n"
            'SPARK_PULSE_DATABASE_URL="postgresql+psycopg://u:p w@db/sp"\n'
            "SPARK_PULSE_REPLICA=1\n"
        )
        monkeypatch.setattr(service, "_get_env_file", lambda scope="system": env)
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(cli, "read_control_only", return_value=True),
        ):
            result = runner.invoke(main, ["install", "--no-start"])
        assert result.exit_code == 0, result.output
        kept = install.call_args.kwargs["env_extra"]
        assert kept["SPARK_PULSE_ROLE"] == "control"
        assert kept["SPARK_PULSE_DATABASE_URL"] == "postgresql+psycopg://u:p w@db/sp"
        assert kept["SPARK_PULSE_REPLICA"] == "1"
        assert install.call_args.kwargs["control_only"] is True

    def test_an_older_control_only_install_gets_its_role_written(
        self, runner, monkeypatch, tmp_path
    ):
        from spark_pulse import service

        # settings.json says control-only, the env file has no role line: the
        # reinstall writes the role so `status` agrees with the unit.
        env = tmp_path / "e.env"
        env.write_text("WEBUI_PORT=8100\n")
        monkeypatch.setattr(service, "_get_env_file", lambda scope="system": env)
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(cli, "read_control_only", return_value=True),
        ):
            result = runner.invoke(main, ["install", "--no-start"])
        assert result.exit_code == 0, result.output
        assert install.call_args.kwargs["control_only"] is True
        assert install.call_args.kwargs["env_extra"] == {"SPARK_PULSE_ROLE": "control"}
        assert "Recorded the control role" in result.output

    def test_the_role_is_claimed_only_after_the_env_file_was_written(
        self, runner, monkeypatch, tmp_path
    ):
        from spark_pulse import service

        env = tmp_path / "e.env"
        env.write_text("WEBUI_PORT=8100\n")
        monkeypatch.setattr(service, "_get_env_file", lambda scope="system": env)
        with (
            patch.object(cli, "install_systemd", side_effect=RuntimeError("no disk")),
            patch.object(cli, "read_control_only", return_value=True),
        ):
            result = runner.invoke(main, ["install", "--no-start"])
        assert result.exit_code != 0
        assert "Recorded the control role" not in result.output

    def test_an_agent_install_that_times_out_says_the_node_may_be_enrolled_and_keeps_its_work_dir(
        self, runner, monkeypatch, tmp_path
    ):
        import os
        import subprocess

        from spark_pulse.agent import bundle

        binary = tmp_path / "agent"
        binary.write_bytes(b"x")
        monkeypatch.setenv("SPARK_PULSE_JOIN_TOKEN", "tok")
        monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(os, "geteuid", lambda: 1000)
        monkeypatch.setattr(bundle, "agent_binary", lambda _t: binary)
        monkeypatch.setattr(bundle, "target_for_machine", lambda *_: "t-musl")

        def hang(argv, **_):
            raise subprocess.TimeoutExpired(argv, 1800)

        monkeypatch.setattr("subprocess.run", hang)
        result = runner.invoke(
            main,
            [
                "install", "--role", "agent", "--join", "http://c:8100",
                "--control", "c:8101", "--enroll-target", "c:8102",
                "--pin", "P", "--bundle-sha256", "t=h",
            ],
        )  # fmt: skip
        assert result.exit_code == 1
        assert "may already be enrolled" in result.output
        left = list((tmp_path / ".cache" / "spark-pulse").glob("agent-install-*"))
        assert len(left) == 1 and (left[0] / "spark-pulse-agent").exists()
        assert str(left[0]) in result.output

    def test_an_explicit_role_replaces_them(self, runner, monkeypatch, tmp_path):
        from spark_pulse import service

        env = tmp_path / "e.env"
        env.write_text("SPARK_PULSE_ROLE=control\nSPARK_PULSE_REPLICA=1\n")
        monkeypatch.setattr(service, "_get_env_file", lambda scope="system": env)
        with (
            patch.object(cli, "install_systemd") as install,
            patch.object(cli, "persist_control_only"),
            patch.object(cli, "read_control_only", return_value=True),
        ):
            result = runner.invoke(main, ["install", "--role", "both", "--no-start"])
        assert result.exit_code == 0, result.output
        assert "env_extra" not in install.call_args.kwargs

    def test_agent_role_refuses_the_service_options(self, runner, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_JOIN_TOKEN", "t")
        result = runner.invoke(
            main, ["install", "--role", "agent", "--port", "9000", "--user"]
        )
        assert result.exit_code == 2
        assert "--port" in result.output and "--user" in result.output

    def test_the_hidden_token_is_stray_under_other_roles(self, runner):
        result = runner.invoke(main, ["install", "--token", "x"])
        assert result.exit_code == 2
        assert "--token" in result.output and "need --role agent" in result.output
