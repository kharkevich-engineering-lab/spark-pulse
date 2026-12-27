"""Functional tests for the benchmarking router.

These tests use the FastAPI TestClient with mocked benchmarking tools.

Usage:
    pytest tests/test_router_benchmarking.py -v
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from spark_pulse import tools
from spark_pulse.app import create_app


@pytest.fixture(autouse=True)
def _benchmarking_on():
    """These tests exercise the feature, so it is on; it is off by default,
    and the API refuses a benchmark then (TestBenchmarkingOff)."""
    from unittest.mock import PropertyMock

    from spark_pulse.config import config

    with (
        patch.object(
            type(config),
            "benchmarking_enabled",
            new_callable=PropertyMock,
            return_value=True,
        ),
        patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.tool_status",
            return_value={"available": True, "reason": "", "install": "pip install x"},
        ),
    ):
        yield


@pytest.fixture
def app_client():
    """Create a test FastAPI app and return a TestClient."""
    app = create_app()
    from fastapi.testclient import TestClient

    return TestClient(app, raise_server_exceptions=False)


# ── Test: GET /api/benchmarks ───────────────────────────────────────────────


class TestListBenchmarks:
    """Test the list benchmarks endpoint."""

    def test_list_benchmarks_endpoint(self, app_client):
        """GET /api/benchmarks returns a list of benchmarks."""
        mock_benchmarks = [
            {
                "benchmark_id": "b1",
                "deployment_id": "dep-1",
                "recipe_id": "qwen3.5-397b",
                "baseline_id": None,
                "status": "completed",
                "started_at": "2026-05-27T10:00:00Z",
                "completed_at": "2026-05-27T10:05:00Z",
                "params": {"benchmarks": ["throughput"]},
                "results": {"throughput": 45.2},
            }
        ]

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.list_benchmarks",
            return_value=mock_benchmarks,
        ):
            resp = app_client.get("/api/benchmarks")

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["benchmark_id"] == "b1"
        assert data[0]["status"] == "completed"

    def test_list_empty_benchmarks(self, app_client):
        """GET /api/benchmarks returns empty list when none exist."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.list_benchmarks",
            return_value=[],
        ):
            resp = app_client.get("/api/benchmarks")

        assert resp.status_code == 200
        assert resp.json() == []


# ── Test: GET /api/benchmarks/latest-by-recipe ──────────────────────────────


class TestLatestByRecipe:
    """Test the latest-by-recipe endpoint."""

    def test_latest_by_recipe_endpoint(self, app_client):
        """GET /api/benchmarks/latest-by-recipe returns dict keyed by recipe_id."""
        mock_result = {
            "r1": {
                "benchmark_id": "b1",
                "recipe_id": "r1",
                "recipe_name": "Model A",
                "status": "completed",
                "started_at": "2026-05-27T00:00:00Z",
                "completed_at": "2026-05-27T01:00:00Z",
                "results": {"throughput": 45.0},
            },
            "r2": {
                "benchmark_id": "b2",
                "recipe_id": "r2",
                "recipe_name": "Model B",
                "status": "completed",
                "started_at": "2026-05-27T02:00:00Z",
                "completed_at": "2026-05-27T03:00:00Z",
                "results": {"throughput": 50.0},
            },
        }

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_latest_by_recipe",
            return_value=mock_result,
        ):
            resp = app_client.get("/api/benchmarks/latest-by-recipe")

        assert resp.status_code == 200
        data = resp.json()
        assert set(data.keys()) == {"r1", "r2"}
        assert data["r1"]["recipe_name"] == "Model A"

    def test_latest_by_recipe_empty(self, app_client):
        """GET /api/benchmarks/latest-by-recipe returns empty dict when none exist."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_latest_by_recipe",
            return_value={},
        ):
            resp = app_client.get("/api/benchmarks/latest-by-recipe")

        assert resp.status_code == 200
        assert resp.json() == {}


# ── Test: GET /api/benchmarks/recipe/{recipe_id} ────────────────────────────


class TestRecipeBenchmarks:
    """Test the recipe-specific benchmarks endpoints."""

    def test_recipe_benchmarks_endpoint(self, app_client):
        """GET /api/benchmarks/recipe/{id} returns benchmarks for a recipe."""
        mock_result = [
            {
                "benchmark_id": "b1",
                "recipe_id": "r1",
                "status": "completed",
                "started_at": "2026-05-25T00:00:00Z",
                "results": {"throughput": 40.0},
            },
            {
                "benchmark_id": "b2",
                "recipe_id": "r1",
                "status": "completed",
                "started_at": "2026-05-27T00:00:00Z",
                "results": {"throughput": 45.0},
            },
        ]

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmarks_for_recipe",
            return_value=mock_result,
        ):
            resp = app_client.get("/api/benchmarks/recipe/r1")

        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 2
        assert all(b["recipe_id"] == "r1" for b in data)

    def test_recipe_benchmarks_empty(self, app_client):
        """GET /api/benchmarks/recipe/{id} returns empty list when no benchmarks."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmarks_for_recipe",
            return_value=[],
        ):
            resp = app_client.get("/api/benchmarks/recipe/missing")

        assert resp.status_code == 200
        assert resp.json() == []

    def test_a_recipe_id_with_a_slash_reaches_both_routes(self, app_client):
        """Recipe ids are `bundled/qwen3.8-27b`; a plain `{recipe_id}` answered
        404 for every one of them."""
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmarks_for_recipe",
                return_value=[],
            ) as listed,
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_recipe_latest",
                return_value={"benchmark_id": "b1"},
            ) as latest,
        ):
            assert app_client.get("/api/benchmarks/recipe/bundled/q").status_code == 200
            assert (
                app_client.get("/api/benchmarks/recipe/bundled/q/latest").status_code
                == 200
            )
        listed.assert_called_once_with("bundled/q")
        latest.assert_called_once_with("bundled/q")

    def test_recipe_latest_endpoint(self, app_client):
        """GET /api/benchmarks/recipe/{id}/latest returns latest for a recipe."""
        mock_result = {
            "benchmark_id": "b2",
            "recipe_id": "r1",
            "status": "completed",
            "started_at": "2026-05-27T00:00:00Z",
            "results": {"throughput": 45.0},
        }

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_recipe_latest",
            return_value=mock_result,
        ):
            resp = app_client.get("/api/benchmarks/recipe/r1/latest")

        assert resp.status_code == 200
        data = resp.json()
        assert data["benchmark_id"] == "b2"

    def test_recipe_latest_not_found(self, app_client):
        """GET /api/benchmarks/recipe/{id}/latest returns 404 when no completed benchmark."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_recipe_latest",
            return_value=None,
        ):
            resp = app_client.get("/api/benchmarks/recipe/missing/latest")

        assert resp.status_code == 404
        data = resp.json()
        assert "benchmark data" in data["detail"].lower()


# ── Test: GET /api/benchmarks/{id} ──────────────────────────────────────────


class TestGetBenchmark:
    """Test the get benchmark endpoint."""

    def test_get_benchmark_endpoint(self, app_client):
        """GET /api/benchmarks/{id} returns a single benchmark."""
        mock_result = {
            "benchmark_id": "abc-def",
            "deployment_id": "dep-x",
            "recipe_id": "model-v1",
            "baseline_id": None,
            "status": "completed",
            "started_at": "2026-05-27T08:00:00Z",
            "completed_at": "2026-05-27T08:02:00Z",
            "params": {"context_length": 2048},
            "results": {"throughput": 38.5},
        }

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
            return_value=mock_result,
        ):
            resp = app_client.get("/api/benchmarks/abc-def")

        assert resp.status_code == 200
        data = resp.json()
        assert data["benchmark_id"] == "abc-def"
        assert data["results"]["throughput"] == 38.5

    def test_get_benchmark_not_found(self, app_client):
        """GET /api/benchmarks/{id} returns 404 for missing ID."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
            return_value=None,
        ):
            resp = app_client.get("/api/benchmarks/nonexistent")

        assert resp.status_code == 404
        data = resp.json()
        assert "not found" in data["detail"]


# ── Test: DELETE /api/benchmarks/{id} ───────────────────────────────────────


def _record(**over):
    record = {
        "benchmark_id": "abc-def",
        "deployment_id": "dep-x",
        "recipe_id": "model-v1",
        "baseline_id": None,
        "status": "completed",
        "started_at": "2026-05-27T08:00:00Z",
        "completed_at": "2026-05-27T08:02:00Z",
        "params": {},
        "results": {"throughput": 38.5},
    }
    record.update(over)
    return record


class TestDeleteBenchmark:
    """A benchmark result is somebody's record, and removing one is theirs too."""

    def test_delete_removes_a_finished_run(self, app_client):
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=_record(),
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.delete_benchmark",
                return_value=True,
            ) as delete,
        ):
            resp = app_client.delete("/api/benchmarks/abc-def")

        assert resp.status_code == 200
        assert resp.json() == {"deleted": "abc-def"}
        delete.assert_called_once_with("abc-def")

    def test_a_failed_run_can_be_deleted_too(self, app_client):
        """'error' is a stopped benchmark, and a bad run is the usual reason."""
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=_record(status="error", results={"error": "boom"}),
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.delete_benchmark",
                return_value=True,
            ),
        ):
            resp = app_client.delete("/api/benchmarks/abc-def")

        assert resp.status_code == 200

    def test_delete_of_a_missing_benchmark_is_a_404(self, app_client):
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=None,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.delete_benchmark",
            ) as delete,
        ):
            resp = app_client.delete("/api/benchmarks/nonexistent")

        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"]
        delete.assert_not_called()

    def test_a_run_that_vanished_between_read_and_write_is_a_404(self, app_client):
        """Retention, or a second operator — either way, not a 500."""
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=_record(),
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.delete_benchmark",
                return_value=False,
            ),
        ):
            resp = app_client.delete("/api/benchmarks/abc-def")

        assert resp.status_code == 404

    @pytest.mark.parametrize("status", ["running", "queued", "pending"])
    def test_a_running_benchmark_is_refused(self, app_client, status):
        """``execute_benchmark`` holds the write mutex and writes the record
        back when it ends, so a mid-run delete either times out or is undone."""
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=_record(status=status, completed_at=None, results=None),
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.delete_benchmark",
            ) as delete,
        ):
            resp = app_client.delete("/api/benchmarks/abc-def")

        assert resp.status_code == 409
        assert status in resp.json()["detail"]
        delete.assert_not_called()


# ── Test: POST /api/benchmarks ──────────────────────────────────────────────


class TestRunBenchmark:
    """Test the run benchmark endpoint."""

    def test_run_benchmark_endpoint(self, app_client):
        """POST /api/benchmarks creates a benchmark with status='running'."""
        mock_result = {
            "benchmark_id": "new-bench-id",
            "deployment_id": "dep-123",
            "recipe_id": "qwen3.5-397b",
            "baseline_id": None,
            "status": "running",
            "started_at": "2026-05-27T12:00:00Z",
            "completed_at": None,
            "params": {"benchmarks": ["throughput"]},
            "results": None,
        }

        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark",
                return_value=mock_result,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.execute_benchmark",
            ),
        ):
            resp = app_client.post(
                "/api/benchmarks",
                json={
                    "deployment_id": "dep-123",
                    "params": {"benchmarks": ["throughput"]},
                },
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["benchmark_id"] == "new-bench-id"
        assert data["status"] == "running"

    def test_run_benchmark_with_baseline(self, app_client):
        """POST /api/benchmarks with baseline_id includes it in the result."""
        mock_result = {
            "benchmark_id": "b2",
            "deployment_id": "dep-1",
            "baseline_id": "baseline-1",
            "status": "running",
            "started_at": "2026-05-27T12:00:00Z",
            "completed_at": None,
            "params": {"benchmarks": ["throughput"]},
            "results": None,
        }

        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark",
                return_value=mock_result,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.execute_benchmark",
            ),
        ):
            resp = app_client.post(
                "/api/benchmarks",
                json={
                    "deployment_id": "dep-1",
                    "baseline_id": "baseline-1",
                },
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["baseline_id"] == "baseline-1"

    def test_run_benchmark_missing_deployment_id(self, app_client):
        """POST /api/benchmarks without deployment_id returns 422."""
        resp = app_client.post(
            "/api/benchmarks",
            json={"params": {"benchmarks": ["throughput"]}},
        )

        assert resp.status_code == 422

    def test_run_benchmark_port_not_allowed(self, app_client):
        """POST /api/benchmarks with disallowed port returns 422."""
        resp = app_client.post(
            "/api/benchmarks",
            json={
                "deployment_id": "dep-1",
                "params": {"port": 22, "benchmarks": ["throughput"]},
            },
        )

        assert resp.status_code == 422
        # Pydantic validation errors return a list of error objects
        data = resp.json()
        detail = str(data)
        assert "not allowed" in detail.lower()

    def test_run_benchmark_port_allowed(self, app_client):
        """POST /api/benchmarks with allowed port (8000) succeeds."""
        mock_result = {
            "benchmark_id": "b1",
            "deployment_id": "dep-1",
            "status": "running",
            "started_at": "2026-05-27T12:00:00Z",
            "completed_at": None,
            "params": {"port": 8000, "benchmarks": ["throughput"]},
            "results": None,
        }

        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark",
                return_value=mock_result,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.execute_benchmark",
            ),
        ):
            resp = app_client.post(
                "/api/benchmarks",
                json={
                    "deployment_id": "dep-1",
                    "params": {"port": 8000, "benchmarks": ["throughput"]},
                },
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["params"]["port"] == 8000


# ── Test: POST /api/benchmarks/compare ──────────────────────────────────────


class TestCompareRuns:
    """Test the compare runs endpoint."""

    def test_compare_success(self, app_client):
        """POST /api/benchmarks/compare returns comparison data."""
        mock_result = {
            "runs": {
                "b1": {
                    "benchmark_id": "b1",
                    "recipe_name": "m1",
                    "started_at": "2026-05-27T00:00:00Z",
                    "results": {"throughput": 40.0},
                },
                "b2": {
                    "benchmark_id": "b2",
                    "recipe_name": "m2",
                    "started_at": "2026-05-27T01:00:00Z",
                    "results": {"throughput": 50.0},
                },
            },
            "base": "b1",
            "groups": [
                {
                    "group": "speed",
                    "figures": [
                        {
                            "key": "single_user_tps",
                            "direction": "higher",
                            "values": {
                                "b1": {"value": 40.0, "percent": None, "verdict": None},
                                "b2": {
                                    "value": 50.0,
                                    "percent": 25.0,
                                    "verdict": "better",
                                },
                            },
                        }
                    ],
                }
            ],
            "run_ids": ["b1", "b2"],
        }

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.compare_runs",
            return_value=mock_result,
        ):
            resp = app_client.post(
                "/api/benchmarks/compare",
                json={"run_ids": ["b1", "b2"]},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["run_ids"] == ["b1", "b2"]
        figure = data["groups"][0]["figures"][0]
        assert figure["values"]["b2"]["verdict"] == "better"

    def test_compare_too_few_runs(self, app_client):
        """POST /api/benchmarks/compare with <2 IDs returns 400."""
        resp = app_client.post(
            "/api/benchmarks/compare",
            json={"run_ids": ["b1"]},
        )

        assert resp.status_code == 400
        data = resp.json()
        assert "at least 2" in data["detail"].lower()

    def test_compare_missing_runs(self, app_client):
        """POST /api/benchmarks/compare with missing IDs returns 404."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.compare_runs",
            return_value=None,
        ):
            resp = app_client.post(
                "/api/benchmarks/compare",
                json={"run_ids": ["b1", "b2"]},
            )

        assert resp.status_code == 404
        data = resp.json()
        assert "not found" in data["detail"]

    def test_compare_runs_of_different_kinds_is_refused_in_words(self, app_client):
        """A picture's seconds are not set beside tokens a second: 409."""
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.compare_runs",
            side_effect=ValueError("these benchmarks measured different kinds"),
        ):
            resp = app_client.post(
                "/api/benchmarks/compare",
                json={"run_ids": ["b1", "b2"]},
            )

        assert resp.status_code == 409
        assert "different kinds" in resp.json()["detail"]

    def test_compare_empty_run_ids(self, app_client):
        """POST /api/benchmarks/compare with empty IDs list returns 400."""
        resp = app_client.post(
            "/api/benchmarks/compare",
            json={"run_ids": []},
        )

        assert resp.status_code == 400


# ── Test: Settings include benchmarking_enabled ──────────────────────────────


class TestSettingsBenchmarkingField:
    """Test that settings API includes benchmarking_enabled."""

    def test_settings_includes_benchmarking_enabled(self, app_client):
        """Settings should include benchmarking_enabled field."""
        resp = app_client.get("/api/settings")
        assert resp.status_code == 200
        data = resp.json()
        assert "benchmarking_enabled" in data
        assert isinstance(data["benchmarking_enabled"], bool)

    def test_config_includes_benchmarking_enabled(self, app_client):
        """Config endpoint should include benchmarking_enabled."""
        resp = app_client.get("/api/config")
        assert resp.status_code == 200
        data = resp.json()
        assert "benchmarking_enabled" in data
        assert isinstance(data["benchmarking_enabled"], bool)


class TestBenchmarkingOff:
    """Off in settings, a benchmark is refused rather than run out of sight.

    The lab: the Runs page reads no benchmarks while the feature is off, yet a
    benchmark started from the row ran, failed at once, and said so only in
    the server log.
    """

    def test_a_benchmark_is_refused_with_where_to_turn_it_on(self, app_client):
        from unittest.mock import PropertyMock

        from spark_pulse.config import config

        with (
            patch.object(
                type(config),
                "benchmarking_enabled",
                new_callable=PropertyMock,
                return_value=False,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark"
            ) as create,
        ):
            resp = app_client.post("/api/benchmarks", json={"deployment_id": "dep-1"})

        assert resp.status_code == 409
        assert "Settings → Features" in resp.json()["detail"]
        create.assert_not_called()


class TestTheToolMissing:
    """The lab: llama-benchy was not installed, the benchmark failed in the
    background, and only the server log said so. Now the click is told."""

    MISSING = {
        "available": False,
        "reason": "llama-benchy is not installed on the control plane",
        "install": "pip install 'spark-pulse[benchmarking]'",
    }

    def test_a_benchmark_is_refused_with_what_to_install(self, app_client):
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.tool_status",
                return_value=self.MISSING,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark"
            ) as create,
        ):
            resp = app_client.post("/api/benchmarks", json={"deployment_id": "dep-1"})

        assert resp.status_code == 503
        assert "pip install 'spark-pulse[benchmarking]'" in resp.json()["detail"]
        create.assert_not_called()

    def test_the_config_tells_the_page_before_the_click(self, app_client):
        with patch(
            "spark_pulse.routers.config.tools.benchmarking.tool_status",
            return_value=self.MISSING,
        ):
            tool = app_client.get("/api/config").json()["benchmarking_tool"]
        assert tool == self.MISSING


class TestSecondBenchmarkOnOneRun:
    def test_it_answers_409_with_the_reason_not_a_500(self):
        from fastapi.testclient import TestClient

        from spark_pulse.tools.benchmarking import BenchmarkBusy

        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark",
            side_effect=BenchmarkBusy("benchmark b1 is still measuring run d1"),
        ):
            response = TestClient(create_app()).post(
                "/api/benchmarks", json={"deployment_id": "d1"}
            )

        assert response.status_code == 409
        assert "still measuring run d1" in response.json()["detail"]


# ── What the server decides: views, detail, recipe, compare base ─────────────


def _chat_results(speed: float) -> dict:
    return {
        "engine": "vllm",
        "node_count": 1,
        "tests": [
            {
                "concurrency": users,
                "context_size": 0,
                "prompt_size": 512,
                "response_size": 128,
                "prefill_phase": False,
                "pp_tps": 2000.0,
                "tg_tps": speed * users**0.8,
                "peak_tps": speed,
                "ttft_ms": 300.0,
            }
            for users in (1, 4)
        ],
    }


def _stored(bid, started, results, status="completed", **kw):
    return {
        "benchmark_id": bid,
        "deployment_id": "dep-1",
        "recipe_id": "r1",
        "recipe_name": "Q",
        "status": status,
        "started_at": started,
        "completed_at": started,
        "params": {},
        "results": results,
        **kw,
    }


class TestViews:
    def _history(self):
        return [
            _stored("old", "2026-05-01T00:00:00Z", _chat_results(50.0)),
            _stored("new", "2026-05-02T00:00:00Z", _chat_results(54.0)),
            _stored(
                "bad", "2026-05-03T00:00:00Z", {"error": "HTTP 400: nope"}, "error"
            ),
            _stored(
                "none",
                "2026-05-04T00:00:00Z",
                {"tests": [{"concurrency": 1, "tg_tps": None}]},
            ),
            _stored(
                "live",
                "2026-05-05T00:00:00Z",
                None,
                "running",
                progress={"done": 2, "total": 10},
            ),
        ]

    def test_every_row_says_what_it_is_and_what_it_found(self, app_client):
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.list_benchmarks",
            return_value=self._history(),
        ):
            rows = {
                b["benchmark_id"]: b["view"]
                for b in app_client.get("/api/benchmarks").json()
            }

        assert rows["new"]["state"] == "measured"
        assert rows["new"]["headline"]["value"] == 54.0
        assert rows["new"]["headline"]["direction"] == "higher"
        assert rows["new"]["change"]["verdict"] == "better"
        assert rows["new"]["change"]["previous_id"] == "old"
        assert (
            rows["bad"]["state"] == "failed"
            and rows["bad"]["reason"] == "HTTP 400: nope"
        )
        assert rows["none"]["state"] == "nothing" and rows["none"]["headline"] is None
        assert rows["live"]["state"] == "measuring"
        assert rows["live"]["progress"] == {"done": 2, "total": 10}

    def test_the_detail_adds_the_settings_the_curves_and_the_table(self, app_client):
        history = self._history()
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_benchmark",
                return_value=history[1],
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.list_benchmarks",
                return_value=history,
            ),
        ):
            view = app_client.get("/api/benchmarks/new").json()["view"]

        assert view["settings"]["users"] == [1, 4]
        assert [p["users"] for p in view["series"]["by_users"]] == [1, 4]
        assert len(view["tests"]) == 2
        assert view["change"]["previous_id"] == "old"

    def test_the_latest_per_recipe_never_offers_one_that_measured_nothing(
        self, app_client
    ):
        history = self._history()
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.get_latest_by_recipe",
                return_value=tools.benchmarking.latest_rows(history),
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.list_benchmarks",
                return_value=history,
            ),
        ):
            latest = app_client.get("/api/benchmarks/latest-by-recipe").json()

        assert latest["r1"]["benchmark_id"] == "new"

    def test_the_compare_base_is_passed_on(self, app_client):
        with patch(
            "spark_pulse.routers.benchmarking.tools.benchmarking.compare_runs",
            return_value={"base": "b2", "groups": [], "run_ids": ["b1", "b2"]},
        ) as compare:
            resp = app_client.post(
                "/api/benchmarks/compare",
                json={"run_ids": ["b1", "b2"], "base_id": "b2"},
            )

        assert resp.json()["base"] == "b2"
        compare.assert_called_once_with(["b1", "b2"], "b2")


class TestRecipeFromTheRun:
    def _post(self, app_client, body, deployment):
        with (
            patch(
                "spark_pulse.routers.benchmarking.tools.deployment_records.get",
                return_value=deployment,
            ),
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.create_benchmark",
                return_value={"benchmark_id": "n", "status": "running"},
            ) as create,
            patch(
                "spark_pulse.routers.benchmarking.tools.benchmarking.execute_benchmark"
            ),
        ):
            resp = app_client.post("/api/benchmarks", json=body)
        assert resp.status_code == 200, resp.text
        return create.call_args.kwargs

    def test_a_caller_that_leaves_the_recipe_out_gets_the_runs(self, app_client):
        sent = self._post(
            app_client,
            {"deployment_id": "d"},
            {"id": "d", "recipe_id": "bundled/q", "name": "Q 27B"},
        )

        assert (sent["recipe_id"], sent["recipe_name"]) == ("bundled/q", "Q 27B")

    def test_what_the_caller_names_is_kept(self, app_client):
        sent = self._post(
            app_client,
            {"deployment_id": "d", "recipe_id": "mine", "recipe_name": "Mine"},
            {"id": "d", "recipe_id": "bundled/q", "name": "Q 27B"},
        )

        assert (sent["recipe_id"], sent["recipe_name"]) == ("mine", "Mine")
