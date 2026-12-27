"""Tests for the deployments dispatcher and the /api/deployments router.

There is one runtime left, so every create is native. What the dispatcher still
decides is what happens to a record made by the *removed* upstream runner: it
routes by the record's own ``runtime`` field, so a deployment that was serving
before the upgrade can still be seen, read, stopped and deleted — see
``TestLegacyRecords``, which is the whole migration contract.
"""

from __future__ import annotations

import importlib
import shutil
import threading
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.engines import EngineRegistry, reset_registry
from spark_pulse.mock.docker import MockDockerClient, MockDockerService
from spark_pulse.tools.atomic_json import StateFileError

# See the note in test_tools_native_runtime.py — the real modules are what run.
dispatch = importlib.import_module("spark_pulse.tools.deploy_dispatch")
nr = importlib.import_module("spark_pulse.tools.native_runtime")
docker_state = importlib.import_module("spark_pulse.tools.backends.docker.state")

records = tools.deployment_records

RECIPE = {
    "id": "qwen3-8b",
    "name": "Qwen3 8B",
    "model": "Qwen/Qwen3-8B",
    "container": "vllm-node",
    "command": "vllm serve Qwen/Qwen3-8B --port {port}",
    "defaults": {"port": 8000},
    "mods": [],
    "env": {},
}

# A recipe whose default parallelism needs two GPUs, and so two Sparks.
_TP2_RECIPE = {
    **RECIPE,
    "command": "vllm serve Qwen/Qwen3-8B --port {port} -tp {tensor_parallel}",
    "defaults": {"port": 8000, "tensor_parallel": 2},
}

CATALOGUE = [{"id": "Qwen/Qwen3-8B", "source": "hf", "path": "/models/qwen3-8b"}]


@pytest.fixture
def env(tmp_path):
    """Temp record file, bundled engine registry, patched recipes/catalogue."""
    reset_registry()
    records = tmp_path / "deployments.json"
    docker = MockDockerService(MockDockerClient())
    with (
        patch.object(type(config), "engine_indexes", property(lambda self: [])),
        patch.object(tools.deployment_records, "RECORDS_FILE", records),
        patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: RECIPE if rid == RECIPE["id"] else None,
        ),
        patch.object(
            tools.models,
            "get_model",
            side_effect=lambda mid: next(
                (m for m in CATALOGUE if m["id"] == mid), None
            ),
        ),
        patch(
            "spark_pulse.tools.backends.docker.planning.get_registry",
            return_value=EngineRegistry(cache_dir=tmp_path / "engine-cache"),
        ),
        patch.object(docker_state, "_docker_service", return_value=docker),
        # Container work goes through the node resolver now, for rank zero of a
        # solo deployment exactly as for a rank on a peer, so the fixture pins
        # the resolver rather than only the process's own service.
        patch.object(
            docker_state, "rank_services", return_value=lambda _address: docker
        ),
    ):
        yield {"records": records, "docker": docker}
        # A deploy that had to pull runs on a background thread. Left running,
        # it writes its record *after* the patch above is released — into the
        # real simulation store, where the next test file finds an image
        # apparently in use. Join before the patch goes away.
        _join_deploy_threads()
    reset_registry()


def _join_deploy_threads(timeout: float = 5.0) -> None:
    """Wait for the runtime's own background threads to finish."""
    for thread in list(threading.enumerate()):
        if thread.name.startswith("native-") and thread.is_alive():
            thread.join(timeout)


@pytest.fixture
def client(env):
    """The app, with its reconciler stopped so sweeps are explicit.

    `lifespan` starts a background thread that converges deleted deployments.
    Left running it races every assertion about the state *between* the
    request and the convergence — which is exactly what these tests are about
    — so they sweep by hand instead. The thread itself is tested in
    `test_tools_reconciler.py`.
    """
    app = create_app()
    with TestClient(app) as test_client:
        tools.reconciler.stop_reconciler()
        yield test_client


# ── Dispatcher routing ──────────────────────────────────────────────────────


class TestDispatchRouting:
    def test_a_create_is_native(self, env):
        record = dispatch.create_deployment("qwen3-8b", "n", {})

        assert record["runtime"] == "native"
        assert record["engine"] == "vllm"
        assert record["container_name"].startswith("spark-pulse-")

    def test_native_takes_a_cluster_request(self, env):
        """A node list does not change which runtime handles the create.

        A cluster is a deployment of size N, so it goes down the same path;
        what it meets there is the native runtime's own limit, raised from the
        runtime rather than from routing.
        """
        with patch.object(
            tools.native_runtime, "create_deployment", return_value={"id": "n"}
        ) as native:
            dispatch.create_deployment("qwen3-8b", "n", {}, nodes=["a", "b"])

        assert native.call_args.kwargs["nodes"] == ["a", "b"]

    def test_the_listing_is_oldest_first(self, env):
        first = dispatch.create_deployment("qwen3-8b", "one", {})
        second = dispatch.create_deployment("qwen3-8b", "two", {})

        listed = dispatch.list_deployments()

        assert [d["id"] for d in listed] == [first["id"], second["id"]]

    def test_plan_starts_nothing(self, env):
        plan = dispatch.plan_deployment("qwen3-8b")

        assert plan["runtime"] == "native"
        assert plan["engine"] == "vllm"
        assert env["docker"].list_managed_containers() == []


class TestModsAreCheckedOncePerDeploy:
    """A mod is judged when the run is planned: in the preview, and before a
    create pulls or starts anything."""

    @pytest.fixture
    def mods(self, env, tmp_path, monkeypatch):
        root = tmp_path / "custom-mods"
        root.mkdir()
        monkeypatch.setattr(tools.custom_files, "_CUSTOM_MODS_DIR", root)

        def add(name, script):
            (root / name).mkdir()
            (root / name / "run.sh").write_text(script)

        def recipe(*names):
            return patch.object(
                tools.recipes,
                "get_recipe",
                side_effect=lambda rid, *a, **kw: {**RECIPE, "mods": list(names)},
            )

        return add, recipe

    def test_a_dangerous_mod_is_shown_in_the_preview_and_refuses_the_create(
        self, client, env, mods
    ):
        add, recipe = mods
        add("bad", "#!/bin/sh\nrm -rf /\n")
        with recipe("bad"):
            planned = client.post(
                "/api/deployments/plan", json={"recipe_id": "qwen3-8b"}
            )
            created = client.post("/api/deployments", json={"recipe_id": "qwen3-8b"})
        assert planned.status_code == 200
        body = planned.json()
        assert body["mod_errors"] and "refused" in body["mod_errors"][0]
        assert any("refused" in w for w in body["warnings"])
        # The pre-flight gate refuses it first, with the same reason.
        assert created.status_code == 409 and "refused" in created.text
        assert env["docker"].list_managed_containers() == []

    def test_a_create_that_skips_the_preflight_is_still_refused(
        self, client, env, mods
    ):
        add, recipe = mods
        add("bad", "#!/bin/sh\nrm -rf /\n")
        with recipe("bad"):
            created = client.post(
                "/api/deployments",
                json={"recipe_id": "qwen3-8b", "skip_preflight": True},
            )
        assert created.status_code == 400 and "refused" in created.text
        assert env["docker"].list_managed_containers() == []

    def test_the_preflight_answers_blocked_with_the_reason(self, client, mods):
        add, recipe = mods
        add("bad", "#!/bin/sh\nrm -rf /\n")
        with recipe("bad"):
            report = client.post(
                "/api/preflight/run", json={"recipe_id": "qwen3-8b"}
            ).json()
        assert report["verdict"] == "blocked"
        [mod_check] = [c for c in report["blocking"] if c["id"] == "mods"]
        assert "refused" in mod_check["observed"]

    def test_a_run_that_is_up_is_not_touched_when_its_mod_goes(self, client, env, mods):
        add, recipe = mods
        add("fix-x", "#!/bin/sh\necho ok\n")
        with recipe("fix-x"):
            created = client.post("/api/deployments", json={"recipe_id": "qwen3-8b"})
            _join_deploy_threads()
        assert created.status_code == 200
        shutil.rmtree(tools.custom_files.custom_mods_dir() / "fix-x")

        tools.reconciler.get_reconciler().sweep()
        tools.reconciler.get_reconciler().check_liveness()

        [record] = client.get("/api/deployments").json()
        assert record["status"] != "error"

    def test_a_warning_is_in_the_preview(self, client, mods):
        add, recipe = mods
        add("fetchy", "#!/bin/sh\ncurl http://example\n")
        with recipe("fetchy"):
            planned = client.post(
                "/api/deployments/plan", json={"recipe_id": "qwen3-8b"}
            )
        assert planned.status_code == 200
        assert any("network" in w for w in planned.json()["warnings"])


# ── Router ──────────────────────────────────────────────────────────────────


class TestPlanEndpoint:
    def test_plan_returns_the_resolved_deployment(self, client):
        response = client.post("/api/deployments/plan", json={"recipe_id": "qwen3-8b"})

        assert response.status_code == 200
        data = response.json()
        assert data["engine"] == "vllm"
        assert data["image_ref"]
        assert data["model"] == "Qwen/Qwen3-8B"
        assert data["launch_command"].startswith("vllm serve")
        assert data["container"]["privileged"] is True
        assert data["ranks"][0]["script"].startswith("#!/usr/bin/env bash")

    def test_plan_accepts_engine_model_and_extra_args(self, client):
        response = client.post(
            "/api/deployments/plan",
            json={
                "recipe_id": "qwen3-8b",
                "engine": "vllm",
                "model": "somebody/other-model",
                "extra_args": ["--enable-prefix-caching"],
                "params": {"port": 9321},
            },
        )

        data = response.json()
        assert data["port"] == 9321
        assert data["launch_command"].endswith("--enable-prefix-caching")
        assert data["model"] == "somebody/other-model"

    def test_plan_never_returns_the_hub_token(self, client):
        """The preview reached a browser with the operator's token in it.

        Every container env carried ``HF_TOKEN`` in clear, so the deploy
        dialog, the API and the MCP tools all handed it out. The container
        still gets it; the answer says only that one is set.
        """
        token = "hf_do_not_leak_0123456789"
        with patch.object(type(config), "hf_token", property(lambda self: token)):
            response = client.post(
                "/api/deployments/plan", json={"recipe_id": "qwen3-8b"}
            )

        assert response.status_code == 200
        assert token not in response.text
        assert response.json()["container"]["env"]["HF_TOKEN"] == nr.REDACTED

    def test_create_never_returns_the_hub_token(self, client):
        token = "hf_do_not_leak_0123456789"
        with patch.object(type(config), "hf_token", property(lambda self: token)):
            response = client.post("/api/deployments", json={"recipe_id": "qwen3-8b"})
            _join_deploy_threads()

        assert response.status_code == 200
        assert token not in response.text

    def test_plan_of_an_unknown_recipe_is_400(self, client):
        response = client.post("/api/deployments/plan", json={"recipe_id": "nope"})
        assert response.status_code == 400
        assert "not found" in response.json()["detail"]

    def test_plan_explains_an_engine_that_cannot_run_the_recipe(self, client):
        response = client.post(
            "/api/deployments/plan", json={"recipe_id": "qwen3-8b", "engine": "sglang"}
        )
        assert response.status_code == 400
        assert "sglang" in response.json()["detail"]


class TestCreateEndpoint:
    def test_create_starts_a_container(self, client, env):
        response = client.post(
            "/api/deployments",
            json={"recipe_id": "qwen3-8b", "name": "x", "engine": "vllm"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["runtime"] == "native"
        assert data["engine"] == "vllm"
        assert data["container_name"] in [
            c.name for c in env["docker"].list_managed_containers()
        ]

    def test_a_recipe_asking_for_two_gpus_on_one_node_is_refused(self, client, env):
        """The old path silently rewrote this to ``-tp 1``; now it says why.

        One GPU per node means two-way tensor parallelism needs two nodes. A
        rewrite hid that from the operator, and the rewrite is gone.
        """
        with patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: _TP2_RECIPE,
        ):
            response = client.post(
                "/api/deployments",
                json={"recipe_id": "qwen3-8b", "name": "x", "params": {}},
            )

        assert response.status_code == 400
        assert "one GPU per node" in response.json()["detail"]

    def test_an_explicit_tensor_parallel_reaches_the_engine(self, client, env):
        """The caller's own params still override the recipe's defaults."""
        with patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: _TP2_RECIPE,
        ):
            response = client.post(
                "/api/deployments",
                json={
                    "recipe_id": "qwen3-8b",
                    "name": "x",
                    "params": {"tensor_parallel": 1},
                },
            )

        assert response.status_code == 200
        assert "-tp 1" in response.json()["launch_command"]

    def test_a_node_list_sizes_the_deployment(self, client):
        """N nodes is a deployment, not a second runtime.

        The dispatcher used to refuse any node list under the native runtime,
        so a multi-node request could only be served by the legacy runner.
        Now it is planned and started by the one path, and the record carries
        the size it was asked for. The addresses are the simulated registry's
        own, because a peer is deployed to by its registry record.
        """
        with patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: _TP2_RECIPE,
        ):
            response = client.post(
                "/api/deployments",
                json={
                    "recipe_id": "qwen3-8b",
                    "name": "x",
                    "nodes": ["192.168.1.100", "10.0.0.11"],
                },
            )

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["node_count"] == 2
        assert [r["rank"] for r in body["ranks"]] == [0, 1]

    def test_an_unregistered_node_is_refused_by_name(self, client):
        """A peer is reached through its registry record, or not at all."""
        with patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: _TP2_RECIPE,
        ):
            response = client.post(
                "/api/deployments",
                json={
                    "recipe_id": "qwen3-8b",
                    "name": "x",
                    "nodes": ["192.168.1.100", "10.9.9.9"],
                },
            )

        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "10.9.9.9" in detail
        assert "not in the node registry" in detail

    def test_create_of_an_unknown_recipe_is_404(self, client):
        response = client.post("/api/deployments", json={"recipe_id": "nope"})
        assert response.status_code == 404


class TestLifecycleEndpoints:
    def _create(self, client):
        return client.post(
            "/api/deployments", json={"recipe_id": "qwen3-8b", "name": "x"}
        ).json()

    def test_get_returns_live_status(self, client):
        created = self._create(client)
        response = client.get(f"/api/deployments/{created['id']}")

        assert response.status_code == 200
        assert response.json()["ready"] is True

    def test_get_unknown_is_404(self, client):
        assert client.get("/api/deployments/nope").status_code == 404

    def test_logs_come_from_the_container(self, client):
        created = self._create(client)
        response = client.get(f"/api/deployments/{created['id']}/logs")

        assert response.status_code == 200
        assert created["container_name"] in response.json()["logs"]

    def test_delete_answers_before_any_node_has_been_asked(self, client, env):
        """The decision is made when the request arrives; the work is not.

        Tearing every rank down on the request's thread made a delete as slow
        as the slowest node, and on a node that had stopped answering, as slow
        as the transport timeout. What the browser waited on was somebody
        else's timeout, over a decision already taken.
        """
        created = self._create(client)

        response = client.delete(f"/api/deployments/{created['id']}")

        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] is True
        assert body["sync"] == "in_progress"
        assert body["intent"] == "stop"
        # Still listed, still running, and now marked: nothing has been torn
        # down yet, and saying "stopped" here is what makes a UI report a
        # container that still holds its GPU as gone.
        listed = client.get("/api/deployments").json()
        assert [(d["status"], d["sync"]) for d in listed] == [
            ("running", "in_progress")
        ]

    def test_the_sweep_is_what_stops_the_container(self, client, env):
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}")

        tools.reconciler.Reconciler().sweep()

        assert created["container_name"] not in [
            c.name for c in env["docker"].list_managed_containers()
        ]
        listed = client.get("/api/deployments").json()
        assert [(d["status"], d["sync"]) for d in listed] == [("stopped", "in_sync")]

    def test_a_stop_is_not_a_removal(self, client, env):
        """Two operations that share a verb in the UI and a method here.

        Stopping a live deployment ends the containers; the record stays,
        because a finished run is history an operator reads. Clearing that
        record is a second, separate decision, and it is asked for by name.
        """
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}")
        tools.reconciler.Reconciler().sweep()
        assert client.get("/api/deployments").json() != []

        second = client.delete(f"/api/deployments/{created['id']}?remove=true")

        assert second.json()["sync"] == "deleting"
        assert second.json()["intent"] == "delete"
        tools.reconciler.Reconciler().sweep()
        assert client.get("/api/deployments").json() == []

    def test_a_repeated_stop_changes_nothing_and_deletes_no_history(self, client, env):
        """A retry of a stop that landed must not clear what it left behind."""
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}")
        tools.reconciler.Reconciler().sweep()
        before = client.get(f"/api/deployments/{created['id']}").json()
        assert before["status"] == "stopped"

        for _ in range(3):
            again = client.delete(f"/api/deployments/{created['id']}")
            assert again.status_code == 200
            assert again.json()["noop"] is True
            assert again.json()["intent"] == "stop"
            tools.reconciler.Reconciler().sweep()

        after = client.get(f"/api/deployments/{created['id']}").json()
        assert after["status"] == "stopped"
        assert after["sync"] == "in_sync"
        assert after["stopped_at"] == before["stopped_at"]

    def test_a_stop_of_a_run_that_failed_leaves_the_failure_to_read(self, client, env):
        created = self._create(client)
        tools.deployment_records.update(
            created["id"], status="error", error_message="the engine exited"
        )

        again = client.delete(f"/api/deployments/{created['id']}")

        assert again.json()["noop"] is True
        kept = client.get(f"/api/deployments/{created['id']}").json()
        assert kept["error_message"] == "the engine exited"

    def test_a_stop_does_not_turn_a_removal_under_way_into_a_stop(self, client, env):
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}?remove=true")

        again = client.delete(f"/api/deployments/{created['id']}")

        assert again.json()["noop"] is True
        assert again.json()["sync"] == "deleting"

    def test_a_removal_of_a_live_run_stops_it_and_clears_the_record(self, client, env):
        created = self._create(client)

        client.delete(f"/api/deployments/{created['id']}?remove=true")
        tools.reconciler.Reconciler().sweep()

        assert client.get("/api/deployments").json() == []
        assert created["container_name"] not in [
            c.name for c in env["docker"].list_managed_containers()
        ]

    def test_removing_a_run_that_is_gone_is_a_404(self, client, env):
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}?remove=true")
        tools.reconciler.Reconciler().sweep()

        assert (
            client.delete(f"/api/deployments/{created['id']}?remove=true").status_code
            == 404
        )

    def test_stopping_twice_is_not_an_error(self, client):
        """An operator clicking again, or a retry, must not 500."""
        created = self._create(client)
        client.delete(f"/api/deployments/{created['id']}")

        second = client.delete(f"/api/deployments/{created['id']}")

        assert second.status_code == 200
        assert second.json()["sync"] == "in_progress"

    def test_list_shows_the_native_deployment(self, client):
        created = self._create(client)
        listed = client.get("/api/deployments").json()

        assert [d["id"] for d in listed] == [created["id"]]
        assert listed[0]["runtime"] == "native"


class TestConfigExposesRuntime:
    def test_api_config_reports_the_runtime(self, client):
        assert client.get("/api/config").json()["runtime"] == "native"

    def test_settings_report_the_runtime(self, client):
        data = client.get("/api/settings").json()
        assert data["runtime"] == "native"
        assert data["deploy_ready_timeout_seconds"] == 900


class TestRuntimeIsAConstant:
    """``native`` is the only runtime, and it is not a setting.

    It was one once, resolved from settings.json or ``SPARK_PULSE_RUNTIME``
    with anything unrecognised falling back to ``native``. There is one deploy
    path, so there is nothing to select: the value is a constant an operator
    can read and cannot set.
    """

    def test_nothing_in_the_environment_can_change_it(self):
        with patch.dict("os.environ", {"SPARK_PULSE_RUNTIME": "nonsense"}):
            assert config.runtime == "native"

    def test_nothing_in_settings_can_change_it(self):
        with patch.dict(config._data, {"runtime": "nonsense"}):
            assert config.runtime == "native"


class TestUnreadableRecordFile:
    """A damaged deployments.json must never read as "nothing is deployed".

    See tests/test_state_durability.py for the store's own guarantees.
    """

    def test_a_missing_record_file_is_an_empty_list(self, env):
        assert not env["records"].exists()
        assert dispatch.list_deployments() == []

    def test_listing_raises_instead_of_reporting_an_empty_cluster(self, env):
        env["records"].write_text('[{"id": "dep-1", "runtime": "nati')

        with pytest.raises(StateFileError) as exc:
            dispatch.list_deployments()

        assert exc.value.path == env["records"]

    def test_the_corrupt_record_file_is_moved_aside(self, env):
        env["records"].write_text("not json at all")

        with pytest.raises(StateFileError):
            dispatch.list_deployments()

        moved = list(env["records"].parent.glob("deployments.json.corrupt.*"))
        assert len(moved) == 1
        assert moved[0].read_text() == "not json at all"
        assert not env["records"].exists()

    def test_creating_a_deployment_leaves_no_temp_file_behind(self, client, env):
        response = client.post(
            "/api/deployments",
            json={"recipe_id": "qwen3-8b", "name": "x", "engine": "vllm"},
        )

        assert response.status_code == 200
        assert tools.deployment_records.load()[0]["id"] == response.json()["id"]
        leftovers = [
            p for p in env["records"].parent.iterdir() if p.name.endswith(".tmp")
        ]
        assert leftovers == []


class TestTheRunsOwnEventHistory:
    """``GET /api/deployments/{id}/events`` — the panel's missing half.

    The expanded row used to show only the frames that had arrived since the
    browser tab was opened, under a line promising thirty days of retention.
    Every published event is now stored, and this is what the row seeds itself
    from before it starts appending live frames.
    """

    def test_a_deploy_leaves_a_timeline_behind_it(self, client):
        created = client.post(
            "/api/deployments",
            json={"recipe_id": "qwen3-8b", "name": "x", "engine": "vllm"},
        )
        assert created.status_code == 200
        deployment_id = created.json()["id"]

        page = client.get(f"/api/deployments/{deployment_id}/events")

        assert page.status_code == 200
        body = page.json()
        assert body["total"] >= 1
        assert "deployment_planned" in {event["type"] for event in body["events"]}
        first = body["events"][0]
        assert set(first) == {
            "event_id",
            "timestamp",
            "type",
            "message",
            "resource",
            "resource_type",
            "node",
            "severity",
        }
        assert first["resource"] == deployment_id

    def test_the_newest_event_comes_first(self, client):
        from spark_pulse.tools import event_log
        from spark_pulse.tools.events import EventType

        nr.publish_event(EventType.DEPLOYMENT_PLANNED, "dep-x", "planned")
        nr.publish_event(EventType.DEPLOYMENT_READY, "dep-x", "serving")

        body = client.get("/api/deployments/dep-x/events").json()

        assert [event["message"] for event in body["events"]] == ["serving", "planned"]
        assert body["total"] == event_log.history("dep-x")["total"] == 2

    def test_limit_pages_the_list_and_before_walks_backwards(self, client):
        from spark_pulse.tools.events import EventType

        for index in range(5):
            nr.publish_event(EventType.DEPLOYMENT_PLANNED, "dep-y", f"event {index}")

        page = client.get("/api/deployments/dep-y/events?limit=2").json()
        assert [e["message"] for e in page["events"]] == ["event 4", "event 3"]
        assert page["total"] == 5

        cursor = page["events"][-1]["timestamp"]
        older = client.get(
            f"/api/deployments/dep-y/events?limit=2&before={cursor}"
        ).json()

        assert [e["message"] for e in older["events"]] == ["event 2", "event 1"]

    def test_a_run_nobody_has_heard_of_is_empty_rather_than_a_404(self, client):
        """The endpoint answers about the log, not about the record."""
        response = client.get("/api/deployments/never-existed/events")

        assert response.status_code == 200
        assert response.json() == {
            "resource": "never-existed",
            "events": [],
            "total": 0,
            "limit": 200,
        }

    def test_removing_a_run_takes_its_timeline_with_it(self, client):
        from spark_pulse.tools.events import EventType

        nr.publish_event(EventType.DEPLOYMENT_PLANNED, "dep-z", "planned")
        tools.deployment_records.save(
            {"id": "dep-z", "status": "stopped", "runtime": "native"}
        )

        tools.deployment_records.delete("dep-z")

        assert client.get("/api/deployments/dep-z/events").json()["total"] == 0
