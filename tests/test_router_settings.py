"""Tests for the /api/settings router.

Only the read half was covered. The write half — which persists to the
operator's own ``~/.config/spark-pulse`` — had no tests at all, which is
precisely why it needs them written carefully: every test here redirects both
config files into tmp_path first, and the process-wide config singleton is
snapshotted and restored, so a run leaves the developer's machine untouched.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from spark_pulse import config as config_module
from spark_pulse.app import create_app
from spark_pulse.config import config


@pytest.fixture(autouse=True)
def private_config_files(tmp_path, monkeypatch):
    """Settings and secrets written into tmp_path, never into ``$HOME``."""
    settings = tmp_path / "settings.json"
    secrets = tmp_path / "secrets.json"
    monkeypatch.setattr(config_module, "_SETTINGS_PATH", settings)
    monkeypatch.setattr(config_module, "_SECRETS_PATH", secrets)
    monkeypatch.delenv("HF_TOKEN", raising=False)

    snapshot = dict(config._data)
    yield {"settings": settings, "secrets": secrets}
    config._data.clear()
    config._data.update(snapshot)


@pytest.fixture
def client():
    with TestClient(create_app()) as test_client:
        yield test_client


# ── Reading ──────────────────────────────────────────────────────────────────


class TestGetSettings:
    def test_the_form_is_given_every_field_it_renders(self, client):
        body = client.get("/api/settings").json()

        assert set(body) == {
            "default_port_range_start",
            "default_port_range_end",
            "webui_port",
            "agent_auto_update",
            "update_check",
            "self_update",
            "job_retention_days",
            "deploy_ready_timeout_seconds",
            "benchmarking_enabled",
            "playground_enabled",
            "assistant_enabled",
            "assistant_model",
            "assistant_approval",
            "assistant_memory",
            "default_engine",
            "engine_indexes",
            "engine_index_cache_ttl_seconds",
            "engines",
            "docker_pull_stall_timeout_seconds",
            "docker",
            "mod",
            "models",
            "memory",
            "doctor",
            "image_registry",
            "env_managed",
            "env_fixed",
            "defaults",
            "environment",
            "cluster",
        }

    def test_a_field_the_environment_owns_is_named_as_such(self, client, monkeypatch):
        monkeypatch.setenv("WEBUI_PORT", "9999")
        config._load()

        body = client.get("/api/settings").json()

        assert body["webui_port"] == 9999
        assert "webui_port" in body["env_managed"]


# ── Writing ──────────────────────────────────────────────────────────────────


class TestUpdateSettings:
    def test_a_saved_setting_is_persisted_and_read_back(
        self, client, private_config_files
    ):
        body = client.put("/api/settings", json={"job_retention_days": 21}).json()

        assert body["job_retention_days"] == 21
        assert json.loads(private_config_files["settings"].read_text()) == {
            "job_retention_days": 21
        }
        assert client.get("/api/settings").json()["job_retention_days"] == 21

    def test_a_null_leaves_the_current_value_alone(self, client):
        client.put("/api/settings", json={"job_retention_days": 21})

        body = client.put("/api/settings", json={"job_retention_days": None}).json()

        assert body["job_retention_days"] == 21

    def test_env_managed_is_never_written_back(self, client, private_config_files):
        client.put("/api/settings", json={"env_managed": ["webui_port"]})

        assert "env_managed" not in json.loads(
            private_config_files["settings"].read_text()
        )

    def test_a_field_the_environment_owns_cannot_be_overwritten(
        self, client, monkeypatch, private_config_files
    ):
        monkeypatch.setenv("WEBUI_PORT", "9999")
        config._load()

        body = client.put("/api/settings", json={"webui_port": 1234}).json()

        assert body["webui_port"] == 9999
        assert json.loads(private_config_files["settings"].read_text()) == {}

    def test_changing_an_engine_setting_rebuilds_the_engine_registry(
        self, client, monkeypatch
    ):
        from spark_pulse.routers import settings as settings_router

        reset_calls: list[int] = []
        monkeypatch.setattr(
            settings_router, "reset_registry", lambda: reset_calls.append(1)
        )

        client.put("/api/settings", json={"default_engine": "sglang"})
        assert len(reset_calls) == 1

        client.put("/api/settings", json={"engine_index_cache_ttl_seconds": 60})
        assert len(reset_calls) == 2

    def test_changing_an_unrelated_setting_leaves_the_registry_alone(
        self, client, monkeypatch
    ):
        from spark_pulse.routers import settings as settings_router

        monkeypatch.setattr(
            settings_router,
            "reset_registry",
            lambda: pytest.fail("the engine registry must not be rebuilt"),
        )

        response = client.put("/api/settings", json={"job_retention_days": 5})

        assert response.status_code == 200
        assert response.json()["job_retention_days"] == 5


# ── Secrets ──────────────────────────────────────────────────────────────────


class TestSecrets:
    def test_an_unset_token_reads_back_empty(self, client):
        assert client.get("/api/settings/secrets").json() == {"hf_token": ""}

    def test_a_saved_token_is_only_ever_returned_masked(
        self, client, private_config_files
    ):
        body = client.put(
            "/api/settings/secrets", json={"hf_token": "hf_verysecret1234"}
        ).json()

        assert body == {"hf_token": "•" * 8 + "1234"}
        assert client.get("/api/settings/secrets").json() == body
        # The real token is on disk, and nowhere in the response.
        assert json.loads(private_config_files["secrets"].read_text()) == {
            "hf_token": "hf_verysecret1234"
        }

    def test_the_secrets_file_is_readable_only_by_its_owner(
        self, client, private_config_files
    ):
        client.put("/api/settings/secrets", json={"hf_token": "hf_secret"})

        mode = private_config_files["secrets"].stat().st_mode & 0o777

        assert mode == 0o600

    def test_surrounding_whitespace_is_not_part_of_the_token(
        self, client, private_config_files
    ):
        client.put("/api/settings/secrets", json={"hf_token": "  hf_padded  "})

        assert json.loads(private_config_files["secrets"].read_text()) == {
            "hf_token": "hf_padded"
        }

    def test_saving_an_empty_token_clears_it(self, client, private_config_files):
        client.put("/api/settings/secrets", json={"hf_token": "hf_secret"})

        body = client.put("/api/settings/secrets", json={"hf_token": "   "}).json()

        assert body == {"hf_token": ""}
        assert json.loads(private_config_files["secrets"].read_text()) == {}

    def test_deleting_the_token_clears_it(self, client, private_config_files):
        client.put("/api/settings/secrets", json={"hf_token": "hf_secret"})

        response = client.delete("/api/settings/secrets/hf_token")

        assert response.json() == {"deleted": "hf_token"}
        assert json.loads(private_config_files["secrets"].read_text()) == {}

    def test_deleting_a_token_that_was_never_saved_is_not_an_error(self, client):
        assert client.delete("/api/settings/secrets/hf_token").json() == {
            "deleted": "hf_token"
        }

    @pytest.mark.parametrize("key", ["aws_secret", "hf_token_2", "password"])
    def test_only_known_secrets_can_be_saved(self, client, key, private_config_files):
        response = client.put("/api/settings/secrets", json={key: "value"})

        assert response.status_code == 400
        assert response.json()["detail"] == f"Unknown secret key: {key}"
        assert not private_config_files["secrets"].exists()

    def test_only_known_secrets_can_be_deleted(self, client):
        response = client.delete("/api/settings/secrets/aws_secret")

        assert response.status_code == 400
        assert response.json()["detail"] == "Unknown secret key: aws_secret"


# ── The nested blocks, and what must stay unwritable ─────────────────────────


class TestTheDockerBlock:
    """``docker:`` is what every deployment's container is actually built with.

    It was reported by no endpoint and refused by the allowlist, so the page
    that showed it rendered its defaults from literals in the JSX — values the
    machine did not have — and posting them back was a 400. The block round
    trips now, and the keys it may carry are named.
    """

    def test_it_is_reported_with_the_values_in_force(self, client):
        block = client.get("/api/settings").json()["docker"]

        assert block["shm_size_gb"] == config.docker_shm_size_gb
        assert block["privileged"] == config.docker_privileged
        assert block["cache_dirs"] == config.docker_cache_dirs

    def test_a_saved_value_is_persisted_and_read_back(
        self, client, private_config_files
    ):
        body = client.put("/api/settings", json={"docker": {"shm_size_gb": 8}}).json()

        assert body["docker"]["shm_size_gb"] == 8
        assert json.loads(private_config_files["settings"].read_text()) == {
            "docker": {"shm_size_gb": 8}
        }

    def test_no_limit_is_not_a_limit_of_zero(self, client):
        """``null`` means "the engine decides"; 0 would cap it at nothing."""
        body = client.put(
            "/api/settings", json={"docker": {"memory_limit_gb": None}}
        ).json()

        assert body["docker"]["memory_limit_gb"] is None

    @pytest.mark.parametrize("dead", ["cluster_image", "ray_port", "gpu_count"])
    def test_a_setting_nothing_reads_is_refused(
        self, client, dead, private_config_files
    ):
        """These three sat in this block and in the settings form with no
        reader anywhere in the backend. Refusing them is what keeps them from
        coming back as configuration that configures nothing."""
        response = client.put("/api/settings", json={"docker": {dead: 1}})

        assert response.status_code == 400
        assert dead in response.json()["detail"]
        assert not private_config_files["settings"].exists()

    def test_a_docker_block_that_is_not_an_object_is_refused(self, client):
        response = client.put("/api/settings", json={"docker": "privileged"})

        assert response.status_code == 400
        assert "must be an object" in response.json()["detail"]

    def test_a_stale_key_in_the_file_does_not_break_the_round_trip(
        self, client, private_config_files
    ):
        """An operator upgrading has ``ray_port`` in their settings.json. The
        GET must not hand back a body its own PUT would then refuse."""
        private_config_files["settings"].write_text(
            json.dumps({"docker": {"ray_port": 29501, "shm_size_gb": 16}})
        )
        config._load()

        body = client.get("/api/settings").json()

        assert "ray_port" not in body["docker"]
        assert client.put("/api/settings", json=body).status_code == 200


class TestTheModBlock:
    def test_the_policy_round_trips(self, client):
        body = client.put(
            "/api/settings", json={"mod": {"network_policy": "deny"}}
        ).json()

        assert body["mod"]["network_policy"] == "deny"

    def test_a_policy_nothing_implements_is_refused(self, client):
        """The three the checker knows are the three it can enforce; anything
        else would read as configured and behave as ``warn``."""
        response = client.put("/api/settings", json={"mod": {"network_policy": "off"}})

        assert response.status_code == 400
        assert "allow, warn, deny" in response.json()["detail"]

    def test_an_unknown_mod_key_is_refused(self, client):
        response = client.put("/api/settings", json={"mod": {"sandbox": True}})

        assert response.status_code == 400
        assert "sandbox" in response.json()["detail"]


class TestTheMemoryBlock:
    def test_it_is_off_by_default(self, client):
        body = client.get("/api/settings").json()

        # Everything that changes a node is off but the tidy of a busy node with
        # no unbroken block; the launch's memory check,
        # which only reads (and drops the page cache when short), is on.
        assert body["memory"] == {
            "compact_before_launch": False,
            "compact_beside_runs": False,
            "check_before_launch": True,
            "launch_wait_seconds": 90,
            "lazy_nccl_communicators": False,
            "node_tuning": [],
            "stall_event_ms": 500,
            "guard": "warn",
        }

    def test_the_memory_guard_is_off_warn_or_stop_and_nothing_else(self, client):
        ok = client.put("/api/settings", json={"memory": {"guard": "off"}})
        assert ok.status_code == 200
        assert client.get("/api/settings").json()["memory"]["guard"] == "off"
        assert config.memory_guard == "off"
        stop = client.put("/api/settings", json={"memory": {"guard": "stop"}})
        assert stop.status_code == 200
        assert config.memory_guard == "stop"
        client.put("/api/settings", json={"memory": {"guard": "off"}})
        # A typo is not another mode.
        for bad in ("Stop", "freeze", "Warn", "", None, True, 1):
            response = client.put("/api/settings", json={"memory": {"guard": bad}})
            assert response.status_code == 400, bad
        assert client.get("/api/settings").json()["memory"]["guard"] == "off"

    def test_the_launch_wait_is_whole_seconds_in_range(self, client):
        ok = client.put("/api/settings", json={"memory": {"launch_wait_seconds": 30}})
        assert ok.status_code == 200
        assert client.get("/api/settings").json()["memory"]["launch_wait_seconds"] == 30
        for bad in (-1, 3601, "90", True, 1.5):
            response = client.put(
                "/api/settings", json={"memory": {"launch_wait_seconds": bad}}
            )
            assert response.status_code == 400, bad

    def test_the_stall_event_threshold_is_whole_milliseconds_in_range(self, client):
        ok = client.put("/api/settings", json={"memory": {"stall_event_ms": 250}})
        assert ok.status_code == 200
        assert client.get("/api/settings").json()["memory"]["stall_event_ms"] == 250
        assert config.memory_stall_event_ms == 250
        for bad in (0, -5, 9, 99, 60_001, "500", True, 1.5):
            response = client.put(
                "/api/settings", json={"memory": {"stall_event_ms": bad}}
            )
            assert response.status_code == 400, bad
        assert client.get("/api/settings").json()["memory"]["stall_event_ms"] == 250

    def test_both_switches_round_trip(self, client):
        body = client.put(
            "/api/settings",
            json={
                "memory": {
                    "compact_before_launch": True,
                    "lazy_nccl_communicators": True,
                }
            },
        ).json()

        assert body["memory"] == {
            "compact_before_launch": True,
            "compact_beside_runs": False,
            "check_before_launch": True,
            "launch_wait_seconds": 90,
            "lazy_nccl_communicators": True,
            "node_tuning": [],
            "stall_event_ms": 500,
            "guard": "warn",
        }
        assert config.memory_compact_before_launch is True
        assert config.memory_lazy_nccl_communicators is True

    def test_an_unknown_memory_key_is_refused(self, client):
        response = client.put("/api/settings", json={"memory": {"swappiness": True}})

        assert response.status_code == 400
        assert "swappiness" in response.json()["detail"]

    def test_a_switch_must_be_a_boolean(self, client):
        response = client.put(
            "/api/settings", json={"memory": {"compact_before_launch": "yes"}}
        )

        assert response.status_code == 400
        assert "compact_before_launch" in response.json()["detail"]


class TestTheNodeCleanUps:
    """``memory.node_tuning`` says which clean-ups the doctor *checks*."""

    def test_none_are_selected_by_default(self, client):
        assert client.get("/api/settings").json()["memory"]["node_tuning"] == []
        assert config.memory_node_tuning == []

    def test_a_selection_round_trips_in_catalogue_order(self, client):
        body = client.put(
            "/api/settings",
            json={"memory": {"node_tuning": ["watermark_boost", "desktop"]}},
        ).json()

        assert body["memory"]["node_tuning"] == ["desktop", "watermark_boost"]
        assert config.memory_node_tuning == ["desktop", "watermark_boost"]

    def test_an_unknown_item_is_refused(self, client):
        response = client.put(
            "/api/settings", json={"memory": {"node_tuning": ["desktop", "avahi"]}}
        )

        assert response.status_code == 400
        assert "avahi" in response.json()["detail"]
        assert config.memory_node_tuning == []

    def test_the_selection_must_be_a_list_of_ids(self, client):
        for bad in ("desktop", [1], {"desktop": True}):
            response = client.put(
                "/api/settings", json={"memory": {"node_tuning": bad}}
            )
            assert response.status_code == 400

    def test_a_hand_edited_unknown_id_is_ignored_when_read(self, monkeypatch):
        monkeypatch.setitem(
            config._data, "memory", {"node_tuning": ["desktop", "nope"]}
        )
        assert config.memory_node_tuning == ["desktop"]
        monkeypatch.setitem(config._data, "memory", {"node_tuning": "desktop"})
        assert config.memory_node_tuning == []


class TestTheEnvironmentReport:
    """Configuration the operator must see and the browser must not change."""

    def test_it_is_reported(self, client):
        environment = client.get("/api/settings").json()["environment"]

        assert environment["auth_enabled"] == config.auth_enabled
        assert environment["cors_allowed_origins"] == config.cors_allowed_origins
        assert "thread_pool_size" not in environment

    def test_sending_it_back_writes_nothing(self, client, private_config_files):
        body = client.get("/api/settings").json()
        body["environment"]["auth_enabled"] = not body["environment"]["auth_enabled"]

        assert client.put("/api/settings", json=body).status_code == 200

        written = json.loads(private_config_files["settings"].read_text())
        assert "environment" not in written
        assert "auth_enabled" not in written

    @pytest.mark.parametrize(
        "key", ["auth_enabled", "oidc_client_secret", "external_url"]
    )
    def test_the_dangerous_settings_stay_unwritable(
        self, client, key, private_config_files
    ):
        """``config.update`` writes into settings.json, which is where these
        are read from. A PUT that could set ``auth_enabled`` would make this
        endpoint the way past every other check in the system."""
        response = client.put("/api/settings", json={key: "anything"})

        assert response.status_code == 400
        assert key in response.json()["detail"]
        assert not private_config_files["settings"].exists()

    def test_a_database_password_is_not_put_on_the_page(self, client, monkeypatch):
        """The host and database answer "which database am I on". The password
        is a credential, and this page is readable over a shoulder."""
        monkeypatch.setenv(
            "SPARK_PULSE_DATABASE_URL", "postgresql+psycopg://pulse:hunter2@db/pulse"
        )

        reported = client.get("/api/settings").json()["environment"]["database_url"]

        assert "hunter2" not in reported
        assert "db/pulse" in reported

    def test_the_user_and_a_password_in_the_query_are_not_shown_either(
        self, client, monkeypatch
    ):
        monkeypatch.setenv(
            "SPARK_PULSE_DATABASE_URL",
            "postgresql+psycopg://pulse:hunter2@db.example:5433/pulse"
            "?password=hunter3&sslmode=require",
        )

        reported = client.get("/api/settings").json()["environment"]["database_url"]

        assert reported == "postgresql+psycopg://db.example:5433/pulse"

    def test_a_file_database_shows_its_path_with_home_as_a_tilde(
        self, client, monkeypatch
    ):
        from pathlib import Path

        path = f"{Path.home()}/.local/share/spark-pulse/db.sqlite"
        monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", f"sqlite:///{path}")

        reported = client.get("/api/settings").json()["environment"]["database_url"]

        assert reported == "sqlite:///~/.local/share/spark-pulse/db.sqlite"
        assert str(Path.home()) not in reported

    def test_the_environment_wins_over_settings_json(self, client, monkeypatch):
        """The bug the e2e backend check caught.

        ``config.database_url`` reads settings.json alone; the engine resolves
        ``SPARK_PULSE_DATABASE_URL`` first. Reporting config's view meant a
        process told to use PostgreSQL by its environment — how a systemd unit
        or a container sets it — showed "sqlite" on the page an operator opens
        to find out which database they are on, while every table sat in
        PostgreSQL.
        """
        config._data["database_url"] = "sqlite:////wrong/answer.db"
        monkeypatch.setenv(
            "SPARK_PULSE_DATABASE_URL", "postgresql+psycopg://pulse@db/spark_pulse"
        )

        environment = client.get("/api/settings").json()["environment"]

        assert environment["database_backend"] == "postgresql+psycopg"
        assert "wrong/answer.db" not in environment["database_url"]

    def test_the_image_registry_is_reported(self, client):
        """How a worker node gets an engine image without every node pulling
        from the internet. It had no UI at all, so "why is this node still
        pulling" had no answer on any page."""
        reported = client.get("/api/settings").json()["environment"]["image_registry"]

        assert reported["mode"] in ("local", "proxy")
        assert reported["port"]

    def test_the_upstream_is_only_reported_for_a_proxy(self, client):
        """A full registry has no upstream to name; reporting one would say
        this node caches something it actually serves itself."""
        config._data["image_registry"] = {"mode": "local"}

        assert (
            client.get("/api/settings").json()["environment"]["image_registry"][
                "upstream"
            ]
            == ""
        )


# ── The cluster this control plane actually has ──────────────────────────────


class TestClusterAvailability:
    """Whether cluster-only recipes are offered.

    The switch used to be the whole answer, so an operator who had enrolled a
    second Spark still saw every multi-node recipe filed under "unavailable"
    until they found a toggle on a page they had no reason to open. The
    registry decides now; the switch is an override that can only add.
    """

    @staticmethod
    def _peer(name: str, state: str):
        from spark_pulse import tools

        return tools.node_registry.NodeRecord(id=f"id-{name}", name=name, state=state)

    @staticmethod
    def _registry(monkeypatch, *peers):
        """The registry this control plane reads, control node included."""
        from spark_pulse import tools

        control = tools.node_registry.NodeRecord(
            id="c0ntr01", name="spark-01", is_control_plane=True, state="healthy"
        )
        monkeypatch.setattr(
            tools.node_registry, "list_nodes", lambda: [control, *peers]
        )

    def test_a_second_node_is_what_makes_cluster_recipes_available(
        self, client, monkeypatch
    ):
        self._registry(monkeypatch, self._peer("spark-02", "healthy"))

        block = client.get("/api/settings").json()["cluster"]

        assert block == {"available": True, "node_count": 2}

    def test_one_node_alone_is_not_a_cluster(self, client, monkeypatch):
        self._registry(monkeypatch)

        block = client.get("/api/settings").json()["cluster"]

        assert block == {"available": False, "node_count": 1}

    def test_the_old_switch_is_gone_and_a_file_that_holds_it_still_loads(
        self, client, monkeypatch
    ):
        """`cluster_enabled` forced the recipes on below two nodes and did
        nothing else. It is not a setting any more: it is neither reported nor
        accepted, and an old settings.json that still carries it loads."""
        self._registry(monkeypatch)
        config._data["cluster_enabled"] = True  # an old file

        body = client.get("/api/settings").json()

        assert "cluster_enabled" not in body
        assert body["cluster"] == {"available": False, "node_count": 1}
        assert (
            client.put("/api/settings", json={"cluster_enabled": True}).status_code
            == 400
        )

    def test_a_peer_out_of_contact_still_counts(self, client, monkeypatch):
        """Unknown is not gone. Availability that flickers with a heartbeat
        would fold the recipes away mid-session."""
        self._registry(monkeypatch, self._peer("spark-02", "unknown"))

        assert client.get("/api/settings").json()["cluster"]["available"] is True

    def test_a_dead_peer_is_not_a_node_to_deploy_across(self, client, monkeypatch):
        self._registry(monkeypatch, self._peer("spark-02", "dead"))

        block = client.get("/api/settings").json()["cluster"]

        assert block == {"available": False, "node_count": 1}

    def test_a_registry_that_cannot_be_read_does_not_fail_the_page(
        self, client, monkeypatch
    ):
        from spark_pulse import tools

        def boom():
            raise RuntimeError("no database here")

        monkeypatch.setattr(tools.node_registry, "list_nodes", boom)

        assert client.get("/api/settings").json()["cluster"]["available"] is False

    def test_the_derived_block_is_reported_never_written(
        self, client, private_config_files
    ):
        """The settings form PUTs back everything it was given. A report that
        round-trips into settings.json would be a fact frozen into config."""
        response = client.put(
            "/api/settings",
            json={"cluster": {"available": True, "node_count": 9}, "webui_port": 8100},
        )

        assert response.status_code == 200
        assert "cluster" not in json.loads(private_config_files["settings"].read_text())


# ── Engine indexes: where every engine comes from ────────────────────────────


class TestEngineIndexes:
    def test_they_are_written_trimmed_and_once_each(self, client, monkeypatch):
        monkeypatch.delenv("SPARK_PULSE_ENGINE_INDEXES", raising=False)
        resp = client.put(
            "/api/settings",
            json={"engine_indexes": [" ghcr.io/a/index:1 ", "ghcr.io/a/index:1", ""]},
        )
        assert resp.status_code == 200
        assert config.engine_indexes == ["ghcr.io/a/index:1"]

    def test_none_at_all_is_refused(self, client, monkeypatch):
        monkeypatch.delenv("SPARK_PULSE_ENGINE_INDEXES", raising=False)
        resp = client.put("/api/settings", json={"engine_indexes": ["  "]})
        assert resp.status_code == 400
        assert "at least one engine index" in resp.json()["detail"]

    def test_the_environment_wins_and_says_so(self, client, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_ENGINE_INDEXES", "ghcr.io/env/index:1")
        # The form saving everything it holds is not an edit of this field.
        same = client.put(
            "/api/settings", json={"engine_indexes": ["ghcr.io/env/index:1"]}
        )
        assert same.status_code == 200
        changed = client.put(
            "/api/settings", json={"engine_indexes": ["ghcr.io/other/index:1"]}
        )
        assert changed.status_code == 409
        assert "SPARK_PULSE_ENGINE_INDEXES" in changed.json()["detail"]

    def test_the_engine_listing_reports_each_index_and_the_default(self, client):
        body = client.get("/api/engines").json()
        assert body["default_indexes"] == [
            "ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/index:latest"
        ]
        assert isinstance(body["indexes_env_managed"], bool)
        for row in body["indexes"]:
            assert set(row) == {"ref", "engines", "fetched_at", "error"}

    def test_an_empty_environment_value_does_not_block_other_saves(
        self, client, monkeypatch
    ):
        monkeypatch.setenv("SPARK_PULSE_ENGINE_INDEXES", "")
        resp = client.put(
            "/api/settings", json={"engine_indexes": [], "job_retention_days": 9}
        )
        assert resp.status_code == 200
        assert config.job_retention_days == 9

    def test_a_repeated_environment_value_reads_as_unchanged(self, client, monkeypatch):
        monkeypatch.setenv("SPARK_PULSE_ENGINE_INDEXES", "ghcr.io/a/i:1,ghcr.io/a/i:1")
        resp = client.put(
            "/api/settings", json={"engine_indexes": ["ghcr.io/a/i:1", "ghcr.io/a/i:1"]}
        )
        assert resp.status_code == 200


class TestControlOnly:
    """`control_plane.agent: off` is reported, never editable (#279)."""

    @pytest.fixture(autouse=True)
    def off(self, monkeypatch):
        from spark_pulse.mock import node_registry

        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        node_registry.reset()
        yield
        monkeypatch.delenv("SPARK_PULSE_CONTROL_AGENT")
        node_registry.reset()

    def test_it_is_reported_and_not_editable(self, client):
        body = client.get("/api/settings").json()
        assert body["environment"]["control_agent"] == "off"
        rejected = client.put("/api/settings", json={"control_agent": "auto"})
        assert rejected.status_code == 400

    def test_the_cluster_block_does_not_count_this_machine(self, client):
        body = client.get("/api/settings").json()
        assert body["cluster"]["node_count"] == len(client.get("/api/nodes").json())


def test_the_environment_block_names_the_store_and_this_replicas_overrides(
    client, monkeypatch
):
    from spark_pulse.config import config

    monkeypatch.setattr(config, "_env_managed", {"webui_port"})
    environment = client.get("/api/settings").json()["environment"]
    assert environment["config_store"] == "files"
    assert environment["env_overrides"] == ["webui_port"]


class TestDefaults:
    """What reset to default means is served, not copied into the page."""

    def test_the_defaults_come_from_the_packaged_file_through_the_same_properties(
        self, client
    ):
        body = client.get("/api/settings").json()
        defaults = body["defaults"]

        assert defaults["default_port_range_start"] == 9000
        assert defaults["default_port_range_end"] == 9100
        assert defaults["deploy_ready_timeout_seconds"] == 900
        assert defaults["job_retention_days"] == 7
        assert defaults["docker"]["memory_limit_gb"] == 110
        assert defaults["docker"]["keep_entrypoint"] is False
        assert defaults["memory"]["check_before_launch"] is True
        assert defaults["memory"]["launch_wait_seconds"] == 90
        assert defaults["doctor"]["sweep_interval_seconds"] == 600
        assert defaults["image_registry"] == {"host": ""}

    def test_a_changed_setting_does_not_change_its_default(self, client):
        client.put("/api/settings", json={"default_port_range_start": 9050})

        body = client.get("/api/settings").json()

        assert body["default_port_range_start"] == 9050
        assert body["defaults"]["default_port_range_start"] == 9000

    def test_the_environment_variable_that_fixes_a_field_is_named(
        self, client, monkeypatch
    ):
        assert client.get("/api/settings").json()["env_fixed"] == {}

        monkeypatch.setenv("SPARK_PULSE_AGENT_AUTO_UPDATE", "false")
        monkeypatch.setenv("SPARK_PULSE_BENCHMARKING_ENABLED", "true")
        body = client.get("/api/settings").json()

        assert body["env_fixed"] == {
            "agent_auto_update": "SPARK_PULSE_AGENT_AUTO_UPDATE",
            "benchmarking_enabled": "SPARK_PULSE_BENCHMARKING_ENABLED",
        }
        # What the environment says is the value; the default is still the file's.
        assert body["agent_auto_update"] is False
        assert body["defaults"]["agent_auto_update"] is True
        assert body["defaults"]["benchmarking_enabled"] is False

    def test_the_environment_block_names_version_file_and_what_the_environment_decides(
        self, client, monkeypatch
    ):
        monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
        env = client.get("/api/settings").json()["environment"]

        assert env["version"]
        assert env["settings_path"].endswith("settings.json")
        assert (
            env["environment_decides"]["control_agent"] == "SPARK_PULSE_CONTROL_AGENT"
        )

    def test_the_defaults_are_not_writable(self, client):
        response = client.put(
            "/api/settings", json={"defaults": {"job_retention_days": 1}}
        )
        assert response.status_code == 200
        assert client.get("/api/settings").json()["job_retention_days"] == 7


class TestNestedBlocksMergeOntoWhatIsStored:
    """A nested block is written leaf by leaf; ``unset`` removes a stored key."""

    def _stored(self, files):
        return json.loads(files["settings"].read_text())

    def _seed(self, files, data):
        files["settings"].write_text(json.dumps(data))
        config._load()

    def test_saving_one_docker_row_keeps_keys_the_page_does_not_know(
        self, client, private_config_files
    ):
        self._seed(
            private_config_files,
            {
                "docker": {
                    "cap_add": ["SYS_NICE"],
                    "devices": ["/dev/infiniband"],
                    "ulimits": {"memlock": -1},
                    "ipc_host": True,
                    "network_host": True,
                }
            },
        )

        assert (
            client.put(
                "/api/settings", json={"docker": {"pids_limit": 2048}}
            ).status_code
            == 200
        )

        assert self._stored(private_config_files)["docker"] == {
            "cap_add": ["SYS_NICE"],
            "devices": ["/dev/infiniband"],
            "ulimits": {"memlock": -1},
            "ipc_host": True,
            "network_host": True,
            "pids_limit": 2048,
        }
        assert config.docker_pids_limit == 2048

    def test_saving_the_memory_limit_writes_no_other_key(
        self, client, private_config_files
    ):
        client.put("/api/settings", json={"docker": {"memory_limit_gb": 96}})

        assert self._stored(private_config_files) == {"docker": {"memory_limit_gb": 96}}

    def test_null_is_a_value_not_a_removal(self, client, private_config_files):
        client.put("/api/settings", json={"docker": {"memory_limit_gb": 96}})
        client.put("/api/settings", json={"docker": {"memory_limit_gb": None}})

        assert self._stored(private_config_files) == {
            "docker": {"memory_limit_gb": None}
        }

    def test_unset_removes_the_stored_key_and_the_default_applies_again(
        self, client, private_config_files
    ):
        self._seed(
            private_config_files,
            {"docker": {"memory_limit_gb": 96, "cap_add": ["SYS_NICE"]}},
        )
        assert config.docker_memory_limit_gb == 96

        body = client.put(
            "/api/settings", json={"unset": ["docker.memory_limit_gb"]}
        ).json()

        assert self._stored(private_config_files) == {
            "docker": {"cap_add": ["SYS_NICE"]}
        }
        assert body["docker"]["memory_limit_gb"] == 110
        assert config.docker_memory_limit_gb == 110

    def test_unsetting_the_last_key_drops_the_block(self, client, private_config_files):
        client.put("/api/settings", json={"memory": {"check_before_launch": False}})
        client.put("/api/settings", json={"unset": ["memory.check_before_launch"]})

        assert self._stored(private_config_files) == {}
        assert config.memory_check_before_launch is True

    def test_a_block_and_its_unset_in_one_save(self, client, private_config_files):
        client.put("/api/settings", json={"docker": {"pids_limit": 1}})
        client.put(
            "/api/settings",
            json={"docker": {"shm_size_gb": 8}, "unset": ["docker.pids_limit"]},
        )

        assert self._stored(private_config_files) == {"docker": {"shm_size_gb": 8}}

    def test_unset_refuses_what_is_not_editable(self, client):
        for bad in (["auth_enabled"], ["docker.nope"], ["nope.key"], "docker.x"):
            assert (
                client.put("/api/settings", json={"unset": bad}).status_code == 400
            ), bad

    def test_the_registry_host_is_merged_and_cleared(
        self, client, private_config_files
    ):
        self._seed(private_config_files, {"image_registry": {"mode": "proxy"}})

        client.put("/api/settings", json={"image_registry": {"host": "control"}})
        assert self._stored(private_config_files)["image_registry"] == {
            "mode": "proxy",
            "host": "control",
        }

        client.put("/api/settings", json={"image_registry": {"host": ""}})
        assert self._stored(private_config_files)["image_registry"] == {"mode": "proxy"}

    def test_an_unstored_pull_stall_of_zero_is_accepted(
        self, client, private_config_files
    ):
        body = client.put(
            "/api/settings", json={"docker_pull_stall_timeout_seconds": 0}
        ).json()

        assert body["docker_pull_stall_timeout_seconds"] == 0


@pytest.mark.parametrize(
    "url, shown",
    [
        ("", ""),
        ("postgresql://pulse:hunter2@db/pulse", "postgresql://db/pulse"),
        ("postgres://pulse@db:5432/pulse", "postgres://db:5432/pulse"),
        (
            "postgresql+psycopg://pulse:p%40ss@[2001:db8::1]:5433/pulse?sslmode=x",
            "postgresql+psycopg://[2001:db8::1]:5433/pulse",
        ),
        ("postgresql://pulse:hunter2@/pulse?host=/run/pg", "postgresql:///pulse"),
        (
            "sqlite:////var/lib/spark-pulse/db.sqlite",
            "sqlite:////var/lib/spark-pulse/db.sqlite",
        ),
        ("sqlite://", "sqlite://"),
        # Credentials the parser cannot tell from a path are never shown.
        ("postgresql:pulse:hunter2@db/pulse", "(unparseable)"),
        ("postgresql:///pulse:hunter2@db", "(unparseable)"),
        ("postgresql+psycopg:pulse:hunter2@db/pulse", "(unparseable)"),
        ("mysql://pulse:hunter2@db/pulse", "(unparseable)"),
        ("pulse:hunter2@db/pulse", "(unparseable)"),
        ("hunter2", "(unparseable)"),
        ("postgresql://pulse:hunter2@db:notaport/pulse", "(unparseable)"),
        ("sqlite://pulse:hunter2@db/x", "(unparseable)"),
    ],
)
def test_a_database_url_is_shown_without_its_credentials(url, shown):
    from spark_pulse.routers.settings import _redacted

    assert _redacted(url) == shown
    assert "hunter2" not in _redacted(url)


class TestTheMergedResultIsChecked:
    """The page sends single leaves, so a pair that must agree is judged merged."""

    def _put(self, client, body):
        return client.put("/api/settings", json=body)

    def test_a_range_that_ends_before_it_starts_is_refused_naming_the_field(
        self, client, private_config_files
    ):
        response = self._put(client, {"default_port_range_start": 9500})

        assert response.status_code == 400
        assert "default_port_range_start" in response.json()["detail"]
        assert not private_config_files["settings"].exists()

    def test_one_end_is_judged_against_the_stored_other(self, client):
        client.put("/api/settings", json={"default_port_range_end": 9800})
        assert self._put(client, {"default_port_range_start": 9700}).status_code == 200
        response = self._put(client, {"default_port_range_end": 9700})
        assert response.status_code == 400
        assert "default_port_range_end" in response.json()["detail"]

    def test_a_swap_limit_under_the_memory_limit_is_refused(self, client):
        response = self._put(
            client, {"docker": {"memory_limit_gb": 100, "memory_swap_limit_gb": 50}}
        )
        assert response.status_code == 400
        assert "docker.memory_swap_limit_gb" in response.json()["detail"]

        assert (
            self._put(
                client,
                {"docker": {"memory_limit_gb": 100, "memory_swap_limit_gb": 100}},
            ).status_code
            == 200
        )

    def test_a_swap_limit_is_judged_against_the_stored_memory_limit(self, client):
        client.put("/api/settings", json={"docker": {"memory_limit_gb": 100}})

        assert (
            self._put(client, {"docker": {"memory_swap_limit_gb": 60}}).status_code
            == 400
        )
        # No limit is not a number to be under.
        assert (
            self._put(client, {"docker": {"memory_limit_gb": None}}).status_code == 200
        )
        assert (
            self._put(client, {"docker": {"memory_swap_limit_gb": 60}}).status_code
            == 200
        )

    def test_unsetting_the_limit_is_judged_at_its_default(self, client):
        client.put(
            "/api/settings",
            json={"docker": {"memory_limit_gb": 40, "memory_swap_limit_gb": 60}},
        )

        # The packaged limit (110) would put the stored swap limit under it.
        response = self._put(client, {"unset": ["docker.memory_limit_gb"]})

        assert response.status_code == 400
        assert "docker.memory_swap_limit_gb" in response.json()["detail"]

    def test_a_key_both_set_and_unset_is_refused(self, client):
        response = self._put(
            client,
            {"docker": {"pids_limit": 1024}, "unset": ["docker.pids_limit"]},
        )

        assert response.status_code == 400
        assert "docker.pids_limit" in response.json()["detail"]

    def test_an_odd_value_already_stored_does_not_block_saving_something_else(
        self, client, private_config_files
    ):
        private_config_files["settings"].write_text(
            json.dumps(
                {
                    "default_port_range_start": 9500,
                    "default_port_range_end": 9100,
                    "docker": {"memory_limit_gb": 100, "memory_swap_limit_gb": 50},
                }
            )
        )
        config._load()

        assert self._put(client, {"job_retention_days": 3}).status_code == 200
        assert self._put(client, {"docker": {"pids_limit": 2048}}).status_code == 200


class TestAnExplicitNullIsNoLimit:
    """A hand-written partial docker block now reads over the packaged one.

    A block with no ``memory_limit_gb`` used to mean no limit and now means the
    packaged 110; ``null`` is the way to say no limit, and it must survive the
    load and reach the container's plan.
    """

    def test_a_block_without_the_key_reads_the_packaged_limit(
        self, private_config_files
    ):
        private_config_files["settings"].write_text(
            json.dumps({"docker": {"pids_limit": 2048}})
        )
        config._load()

        assert config.docker_memory_limit_gb == 110
        assert config.docker_pids_limit == 2048

    def test_null_survives_the_load(self, private_config_files):
        private_config_files["settings"].write_text(
            json.dumps({"docker": {"memory_limit_gb": None}})
        )
        config._load()

        assert config.docker_memory_limit_gb is None
        assert config.docker_shm_size_gb == 64

    def test_null_reaches_the_plan_as_no_limit(self, client, private_config_files):
        private_config_files["settings"].write_text(
            json.dumps({"docker": {"memory_limit_gb": None}})
        )
        config._load()
        recipe = client.get("/api/recipes").json()[0]["id"]

        plan = client.post(
            "/api/deployments/plan", json={"recipe_id": recipe, "params": {}}
        ).json()

        assert plan["container"]["memory_limit_gb"] is None

        private_config_files["settings"].write_text(json.dumps({"docker": {}}))
        config._load()
        plan = client.post(
            "/api/deployments/plan", json={"recipe_id": recipe, "params": {}}
        ).json()
        assert plan["container"]["memory_limit_gb"] == 110


@pytest.mark.parametrize(
    ("fleet", "counts"),
    [
        ("", {"mac": 0, "pc": 0, "other": 2}),
        ("every-kind", {"mac": 1, "pc": 1, "other": 2}),
        ("pc-only", {"mac": 0, "pc": 1, "other": 0}),
        ("mac-only", {"mac": 1, "pc": 0, "other": 0}),
    ],
)
def test_the_settings_say_which_kinds_of_machine_there_are(
    client, monkeypatch, fleet, counts
):
    from spark_pulse.mock import node_registry

    monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", fleet)
    node_registry.reset()
    try:
        assert client.get("/api/settings").json()["environment"]["machines"] == counts
    finally:
        monkeypatch.undo()
        node_registry.reset()
