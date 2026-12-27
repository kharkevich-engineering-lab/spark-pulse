"""Tests for the /api/models router, driven by the simulation-mode mock tools."""

import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.mock import models as mock_models


@pytest.fixture
def client(monkeypatch):
    """Serve the router from the mock model tools regardless of SIMULATION_MODE."""
    from spark_pulse.mock import docker as mock_docker

    mock_docker.reset_mock()  # a container left by another file is adopted as a run
    monkeypatch.setattr(tools, "models", mock_models)
    mock_models._deleted.clear()
    mock_models._jobs.clear()
    mock_models._cancelled.clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


def _wait(client, job_id, states, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/api/models/downloads/{job_id}").json()
        if job["status"] in states:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} never reached {states}")


class TestCatalogue:
    def test_list_models(self, client):
        response = client.get("/api/models")
        assert response.status_code == 200
        models = response.json()["models"]
        assert len(models) >= 4
        assert {"id", "size_bytes", "revision", "config", "referenced_by"} <= set(
            models[0]
        )

    def test_catalogue_has_a_quantized_model(self, client):
        models = client.get("/api/models").json()["models"]
        quantized = [m for m in models if (m["config"] or {}).get("quantization")]
        assert quantized

    def test_get_model_by_nested_id(self, client):
        response = client.get("/api/models/openai/gpt-oss-120b")
        assert response.status_code == 200
        assert response.json()["id"] == "openai/gpt-oss-120b"

    def test_get_unknown_model_404(self, client):
        response = client.get("/api/models/nope/nope")
        assert response.status_code == 404


class TestSources:
    def test_get_sources(self, client):
        sources = client.get("/api/models/sources").json()["sources"]
        assert [s["name"] for s in sources] == ["hf", "mirror", "local"]

    def test_put_sources(self, client):
        body = {
            "sources": [
                {
                    "name": "hf",
                    "type": "hf_hub",
                    "endpoint": "https://huggingface.co",
                    "token_secret": "hf_token",
                },
                {"name": "vault", "type": "local_path", "path": "/srv/models"},
            ]
        }
        response = client.put("/api/models/sources", json=body)
        assert response.status_code == 200
        assert [s["name"] for s in response.json()["sources"]] == ["hf", "vault"]

    def test_put_sources_rejects_non_list(self, client):
        assert (
            client.put("/api/models/sources", json={"sources": {}}).status_code == 400
        )

    def test_put_sources_rejects_invalid_entry(self, client):
        response = client.put(
            "/api/models/sources", json={"sources": [{"type": "hf_hub"}]}
        )
        assert response.status_code == 400
        assert "name is required" in response.json()["detail"]


class TestDownloads:
    def test_download_lifecycle(self, client):
        response = client.post(
            "/api/models/download", json={"model": "acme/tiny", "source": "hf"}
        )
        assert response.status_code == 200
        job = response.json()
        assert job["status"] in ("queued", "running")
        assert job["bytes_total"] > 0

        listed = client.get("/api/models/downloads").json()["jobs"]
        assert [j["id"] for j in listed] == [job["id"]]

        done = _wait(client, job["id"], ("completed", "failed"))
        assert done["status"] == "completed"
        assert done["bytes_done"] == done["bytes_total"]
        assert done["path"]

    def test_download_requires_model(self, client):
        assert client.post("/api/models/download", json={}).status_code == 400

    def test_download_rejects_bad_allow_patterns(self, client):
        response = client.post(
            "/api/models/download", json={"model": "acme/tiny", "allow_patterns": "x"}
        )
        assert response.status_code == 400

    def test_download_unknown_source(self, client):
        response = client.post(
            "/api/models/download", json={"model": "acme/tiny", "source": "nope"}
        )
        assert response.status_code == 400
        assert "Unknown model source" in response.json()["detail"]

    def test_an_identical_second_request_gets_the_running_job_back(self, client):
        """A deploy waiting on a model retries this; it must not fork a copy."""
        first = client.post(
            "/api/models/download",
            json={"model": "acme/tiny", "source": "hf", "allow_patterns": ["*.gguf"]},
        ).json()
        second = client.post(
            "/api/models/download",
            json={"model": "acme/tiny", "source": "hf", "allow_patterns": ["*.gguf"]},
        )

        assert second.status_code == 200
        assert second.json()["id"] == first["id"]

    def test_a_different_request_while_one_runs_is_409_naming_the_job(self, client):
        first = client.post(
            "/api/models/download", json={"model": "acme/tiny", "source": "hf"}
        ).json()

        response = client.post(
            "/api/models/download",
            json={"model": "acme/tiny", "source": "hf", "allow_patterns": ["*.gguf"]},
        )

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["job"]["id"] == first["id"]
        assert first["id"] in detail["message"]

    def test_download_status_404(self, client):
        assert client.get("/api/models/downloads/nope").status_code == 404

    def test_cancel_download(self, client):
        job = client.post("/api/models/download", json={"model": "acme/tiny"}).json()
        response = client.post(f"/api/models/downloads/{job['id']}/cancel")
        assert response.status_code == 200
        final = _wait(client, job["id"], ("cancelled", "completed"))
        assert final["status"] == "cancelled"

    def test_cancel_unknown_job_404(self, client):
        assert client.post("/api/models/downloads/nope/cancel").status_code == 404


class TestDistribution:
    def test_sync(self, client):
        response = client.post(
            "/api/models/openai/gpt-oss-120b/sync", json={"nodes": ["n1", "n2"]}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert [r["node"] for r in body["results"]] == ["n1", "n2"]

    def test_sync_requires_nodes(self, client):
        response = client.post("/api/models/openai/gpt-oss-120b/sync", json={})
        assert response.status_code == 400

    def test_sync_unknown_model(self, client):
        response = client.post("/api/models/nope/nope/sync", json={"nodes": ["n1"]})
        assert response.status_code == 400

    def test_sync_reports_per_node_state_and_bytes(self, client):
        body = client.post(
            "/api/models/openai/gpt-oss-120b/sync", json={"nodes": ["n1"]}
        ).json()
        row = body["results"][0]
        assert row["state"] == "verified"
        assert row["published"] is True
        assert row["token_sent"] is False
        assert row["bytes_done"] == body["bytes_total"] > 0
        assert row["verified_at"]

    def test_presence(self, client):
        response = client.get("/api/models/openai/gpt-oss-120b/presence?nodes=n1,n2")
        assert response.status_code == 200
        body = response.json()
        assert body["local"] is True
        assert [n["node"] for n in body["nodes"]] == ["n1", "n2"]

    def test_presence_distinguishes_the_three_states(self, client):
        body = client.get(
            "/api/models/openai/gpt-oss-120b/presence?nodes=n1,n2,n3"
        ).json()
        states = [n["state"] for n in body["nodes"]]
        assert states == ["verified", "partial", "absent"]
        partial = body["nodes"][1]
        assert partial["present"] is False
        assert partial["missing"], "a partial node must say what it is missing"
        assert 0 < partial["bytes_present"] < partial["bytes_expected"]

    def test_verify_reports_the_local_verdict(self, client):
        body = client.get("/api/models/openai/gpt-oss-120b/verify").json()
        assert body["state"] == "verified"
        assert body["revision"]

    def test_verify_can_cross_check_against_the_hub(self, client):
        body = client.get(
            "/api/models/openai/gpt-oss-120b/verify", params={"use_cli": "true"}
        ).json()
        assert body["hub_cli"]["state"] == "verified"

    def test_verify_of_an_unknown_model_is_absent(self, client):
        body = client.get("/api/models/nope/nope/verify").json()
        assert body["state"] == "absent"

    def test_presence_accepts_a_revision_and_a_deep_flag(self, client):
        response = client.get(
            "/api/models/openai/gpt-oss-120b/presence",
            params={"nodes": "n1", "revision": "abc123", "deep": "true"},
        )
        assert response.status_code == 200
        assert response.json()["revision"] == "abc123"


class TestDelete:
    def test_delete(self, client):
        response = client.delete("/api/models/openai/gpt-oss-120b")
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] == "openai/gpt-oss-120b"
        assert client.get("/api/models/openai/gpt-oss-120b").status_code == 404

    def test_delete_unknown_404(self, client):
        assert client.delete("/api/models/nope/nope").status_code == 404

    def test_delete_in_use_conflicts(self, client, monkeypatch):
        from spark_pulse.tools import repo_locks

        monkeypatch.setattr(repo_locks, "runs_reading", lambda _model: ["dep1"])
        response = client.delete("/api/models/openai/gpt-oss-120b")
        assert response.status_code == 409
        assert "in use" in response.json()["detail"]

    def test_delete_of_a_model_under_a_copy_conflicts(self, client):
        from spark_pulse.tools import repo_locks

        with repo_locks.repo_lock("openai/gpt-oss-120b"):
            response = client.delete("/api/models/openai/gpt-oss-120b")
        assert response.status_code == 409
        assert "being copied" in response.json()["detail"]

    def test_a_sync_of_a_model_under_a_copy_conflicts_not_bad_request(self, client):
        from spark_pulse.tools import repo_locks

        with repo_locks.repo_lock("openai/gpt-oss-120b"):
            response = client.post(
                "/api/models/openai/gpt-oss-120b/sync", json={"nodes": ["n1"]}
            )
        assert response.status_code == 409


class TestSseRoute:
    def test_models_stream_registered(self):
        from spark_pulse.sse import router

        assert "/sse/models" in {r.path for r in router.routes}


class TestDownloadsOnANode:
    def _peer(self, client):
        nodes = client.get("/api/nodes").json()
        nodes = nodes.get("nodes", nodes) if isinstance(nodes, dict) else nodes
        return next(n for n in nodes if not n.get("is_control_plane"))

    def test_a_request_can_name_the_node_and_the_job_says_so(self, client):
        peer = self._peer(client)
        response = client.post(
            "/api/models/download",
            json={"model": "acme/tiny", "source": "hf", "node": peer["id"]},
        )
        assert response.status_code == 200, response.text
        job = response.json()
        assert job["target"] == "node" and job["node"] == peer["id"]
        done = _wait(client, job["id"], ("completed", "failed", "cancelled"))
        assert done["status"] == "completed", done

    def test_an_unknown_node_is_a_400_naming_it(self, client):
        response = client.post(
            "/api/models/download", json={"model": "acme/tiny", "node": "nowhere"}
        )
        assert response.status_code == 400
        assert "nowhere" in response.text

    def test_the_setting_is_validated_and_reported(self, client):
        assert client.get("/api/settings").json()["models"] == {
            "download_on": "control",
            "replicate_via": "auto",
            "narrow_after_start": False,
        }
        bad = client.put("/api/settings", json={"models": {"download_on": "elsewhere"}})
        assert bad.status_code == 400 and "control, auto or node" in bad.text
        ghost = client.put(
            "/api/settings", json={"models": {"download_on": "node:ghost"}}
        )
        assert ghost.status_code == 400
        padded = client.put(
            "/api/settings", json={"models": {"download_on": "  auto "}}
        )
        assert padded.json()["models"]["download_on"] == "auto"
        cleared = client.put("/api/settings", json={"models": {"download_on": None}})
        assert cleared.status_code == 200
        assert cleared.json()["models"]["download_on"] == "control"
        ok = client.put("/api/settings", json={"models": {"download_on": "auto"}})
        assert ok.status_code == 200
        assert client.get("/api/settings").json()["models"]["download_on"] == "auto"

    def test_narrow_after_start_is_validated_and_reported(self, client):
        for bad in ("off", 0, "false"):
            refused = client.put(
                "/api/settings", json={"models": {"narrow_after_start": bad}}
            )
            assert refused.status_code == 400 and "true or false" in refused.text
        on = client.put("/api/settings", json={"models": {"narrow_after_start": True}})
        assert on.status_code == 200
        assert (
            client.get("/api/settings").json()["models"]["narrow_after_start"] is True
        )
        cleared = client.put(
            "/api/settings", json={"models": {"narrow_after_start": None}}
        )
        assert cleared.json()["models"]["narrow_after_start"] is False

    def test_replicate_via_is_validated_and_reported(self, client):
        bad = client.put("/api/settings", json={"models": {"replicate_via": "ftp"}})
        assert bad.status_code == 400 and "auto, rsync, pull" in bad.text
        ok = client.put("/api/settings", json={"models": {"replicate_via": "pull"}})
        assert ok.status_code == 200
        assert client.get("/api/settings").json()["models"]["replicate_via"] == "pull"
        cleared = client.put("/api/settings", json={"models": {"replicate_via": None}})
        assert cleared.json()["models"]["replicate_via"] == "auto"
