"""Unit tests for the simulation-mode benchmarking tool.

pytest-env forces SIMULATION_MODE=1, so ``from spark_pulse.tools import
benchmarking`` — and every ``"spark_pulse.tools.benchmarking..."`` patch target
below — resolves to ``spark_pulse/mock/benchmarking.py``.  This file therefore
exercises the *mock*: records, execution, list operations and comparison logic
as simulation mode implements them.  The real module is covered by
``tests/test_tools_benchmarking_real.py``.

Usage:
    pytest tests/test_tools_benchmarking.py -v
"""

from __future__ import annotations

import json
import sys
import time
from unittest import mock

import pytest

from spark_pulse.tools import benchmark_figures

# ── Relative timestamps ──────────────────────────────────────────────────────
#
# The retention window is 90 days, so fixture timestamps must be relative to
# now — hardcoded dates silently start failing once they age past the window.


def _ago(days: float) -> str:
    """An ISO-8601 UTC timestamp `days` days before now."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))


_DAY1 = _ago(3)  # oldest of the three recent fixtures
_DAY2 = _ago(2)
_DAY3 = _ago(1)  # newest
_DAY3_LATER = _ago(1 - 1 / 24)  # an hour after _DAY3
_LONG_AGO = _ago(400)  # well outside the retention window


def _chat(speed: float) -> dict:
    """Stored chat results: the per-test table, from which every figure is read."""
    return {
        "tests": [
            {
                "concurrency": 1,
                "context_size": 0,
                "prompt_size": 512,
                "response_size": 128,
                "prefill_phase": False,
                "pp_tps": speed * 20,
                "tg_tps": speed,
                "peak_tps": speed,
                "ttft_ms": 400.0,
            }
        ]
    }


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture()
def _bench_path(monkeypatch, tmp_path):
    """Point the benchmarks file at a temp location and reset cache."""
    monkeypatch.setattr(
        "spark_pulse.tools.benchmarking._BENCHMARKS_PATH",
        tmp_path / "benchmarks.json",
    )
    # Also reset the in-memory cache so tests don't see stale data
    from spark_pulse.tools import benchmarking

    benchmarking._reset_cache()
    monkeypatch.setattr(
        "spark_pulse.tools.benchmarking._RETENTION_DAYS",
        90,
    )
    return tmp_path


@pytest.fixture()
def mock_llama_benchy(monkeypatch):
    """Inject a mock llama_benchy into sys.modules."""
    mock_llama_benchy = mock.MagicMock()
    mock_llama_benchy.run = mock.MagicMock(return_value={})
    monkeypatch.setitem(sys.modules, "llama_benchy", mock_llama_benchy)
    return mock_llama_benchy


# ── create_benchmark ─────────────────────────────────────────────────────────


class TestCreateBenchmark:
    """Test the create_benchmark function."""

    def test_create_returns_id_and_running_status(self, monkeypatch, _bench_path):
        """create_benchmark returns a dict with benchmark_id and status='running'."""
        from spark_pulse.tools import benchmarking

        result = benchmarking.create_benchmark(
            deployment_id="dep-123",
            params={"model": "test"},
            recipe_id="qwen3.5-397b",
            recipe_name="Qwen 3.5 397B",
        )

        assert "benchmark_id" in result
        assert result["status"] == "running"
        assert result["deployment_id"] == "dep-123"
        assert result["recipe_id"] == "qwen3.5-397b"
        assert result["completed_at"] is None
        assert result["params"] == {"model": "test"}

    def test_create_persists_to_disk(self, monkeypatch, _bench_path):
        """create_benchmark persists the record to the benchmarks file."""
        from spark_pulse.tools import benchmarking

        benchmarking.create_benchmark("dep-1", recipe_id="r1", recipe_name="Test")

        path = _bench_path / "benchmarks.json"
        data = json.loads(path.read_text())
        assert len(data) == 1
        assert data[0]["deployment_id"] == "dep-1"
        assert data[0]["recipe_id"] == "r1"

    def test_create_default_params_empty(self, monkeypatch, _bench_path):
        """create_benchmark defaults params to empty dict when not provided."""
        from spark_pulse.tools import benchmarking

        result = benchmarking.create_benchmark("dep-1")
        assert result["params"] == {}


# ── execute_benchmark ────────────────────────────────────────────────────────


class TestExecuteBenchmark:
    """Test the execute_benchmark function."""

    def test_execute_completes_with_mock_llama_benchy(
        self, monkeypatch, _bench_path, mock_llama_benchy
    ):
        """execute_benchmark sets status='completed' and stores results."""
        from spark_pulse.tools import benchmarking

        record = benchmarking.create_benchmark(
            "dep-1",
            params={"model": "m", "benchmarks": ["throughput"]},
        )
        benchmark_id = record["benchmark_id"]

        assert record["status"] == "running"

        benchmarking.execute_benchmark(benchmark_id)

        updated = benchmarking.get_benchmark(benchmark_id)
        assert updated is not None
        assert updated["status"] == "completed"
        assert updated["completed_at"] is not None
        results = updated["results"]
        # The real summary of a simulated llama-benchy report: the table, from
        # which the headline is read; no average is stored.
        assert results["kind"] == "chat" and results["tests"]
        assert "throughput" not in results
        assert benchmark_figures.usable(updated)

    @pytest.mark.parametrize("kind", ["image", "video"])
    def test_a_picture_or_clip_run_gets_seconds_in_the_real_shape(
        self, monkeypatch, _bench_path, kind
    ):
        """Simulation answers what the real driver does: seconds for one, the
        settings asked, and no token figures. No llama-benchy is needed."""
        from spark_pulse import tools
        from spark_pulse.tools import benchmarking

        monkeypatch.setattr(
            tools.deploy_dispatch,
            "get_deployment",
            lambda _id: {"id": "dep-1", "serves": kind},
        )
        record = benchmarking.create_benchmark("dep-1", params={"requests": 2})

        benchmarking.execute_benchmark(record["benchmark_id"])

        updated = benchmarking.get_benchmark(record["benchmark_id"])
        assert updated["status"] == "completed"
        results = updated["results"]
        assert results["kind"] == kind and results["items"] == 2
        assert results["seconds_min"] <= results["seconds_per_item"]
        assert results["seconds_per_item"] <= results["seconds_max"]
        assert "throughput" not in results

    @pytest.mark.parametrize(
        ("serves", "engine"),
        [("image", "vllm-omni"), ("embedding", "vllm"), ("chat", "sglang")],
    )
    def test_a_simulated_result_names_the_engine_its_run_is_on(
        self, monkeypatch, _bench_path, serves, engine
    ):
        """The summary has a row per engine, in simulation as on a cluster:
        one recipe benchmarked on two simulated engines is two rows."""
        from spark_pulse import tools
        from spark_pulse.tools import benchmarking

        monkeypatch.setitem(sys.modules, "llama_benchy", None)
        runs = {
            "dep-1": {"id": "dep-1", "serves": serves, "engine": engine},
            "dep-2": {"id": "dep-2", "serves": serves, "engine": "other-engine"},
        }
        monkeypatch.setattr(tools.deploy_dispatch, "get_deployment", runs.get)
        for deployment_id in runs:
            record = benchmarking.create_benchmark(deployment_id, recipe_id="r")
            benchmarking.execute_benchmark(record["benchmark_id"])
            done = benchmarking.get_benchmark(record["benchmark_id"])
            assert done["results"]["engine"] == runs[deployment_id]["engine"]

        rows = benchmarking.get_latest_by_recipe()
        assert {b["results"]["engine"] for b in rows.values()} == {
            engine,
            "other-engine",
        }
        assert set(rows) in ({"r", f"r@{engine}"}, {"r", "r@other-engine"})

    def test_a_simulated_clip_says_its_own_size_and_frames(
        self, monkeypatch, _bench_path
    ):
        """A clip asked for in seconds names no frame size; the real driver
        reads it off the file, and the simulation answers the same keys so
        the summary's Size and frames are drawn from something."""
        from spark_pulse import tools
        from spark_pulse.tools import benchmarking

        monkeypatch.setattr(
            tools.deploy_dispatch,
            "get_deployment",
            lambda _id: {"id": "dep-1", "serves": "video"},
        )
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])

        results = benchmarking.get_benchmark(record["benchmark_id"])["results"]
        assert results["settings"] == {"seconds": 3}
        assert results["clip_size"] == "1280x704"
        assert results["clip_frames"] == 73
        assert results["frames_per_second"] > 0

    def test_an_embedding_run_gets_texts_a_second_in_the_real_shape(
        self, monkeypatch, _bench_path
    ):
        """Simulation answers the keys the real embedding driver does."""
        import importlib

        from spark_pulse import tools
        from spark_pulse.tools import benchmarking

        monkeypatch.setattr(
            tools.deploy_dispatch,
            "get_deployment",
            lambda _id: {"id": "dep-1", "serves": "embedding"},
        )
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 2, "batch_size": 4}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = benchmarking.get_benchmark(record["benchmark_id"])["results"]
        assert results["kind"] == "embedding"
        assert results["requests"] == 2 and results["texts"] == 8
        assert results["texts_per_second"] > 0
        real = importlib.import_module("spark_pulse.tools.benchmarking")
        tools.benchmarking = benchmarking  # the import rebinds the attribute
        shape = real._summarize_embedding(
            "m", {"batch_size": 4, "words": 1}, [{"seconds": 1.0, "tokens": 1}], None, 8
        )
        # The summary's own keys, and what the benchmark adds about the node
        # whatever the kind (`_host_figures`, `_ready_seconds`).
        host = real._host_figures(real._HostSampler(""), {}, "embedding")
        assert results.keys() == shape.keys() | host.keys() | {"ready_seconds"}

    def test_execute_missing_benchmark_id(self, monkeypatch, _bench_path):
        """execute_benchmark silently does nothing for missing ID."""
        from spark_pulse.tools import benchmarking

        # Should not raise
        benchmarking.execute_benchmark("nonexistent-id")

        # File should be unchanged (still empty or whatever it was)
        path = _bench_path / "benchmarks.json"
        if path.exists():
            data = json.loads(path.read_text())
            assert len(data) == 0

    @pytest.mark.parametrize(
        ("engine", "counted"), [("sglang", "usage"), ("vllm", "token_ids")]
    )
    def test_a_simulated_chat_counts_tokens_as_the_real_driver_would(
        self, monkeypatch, _bench_path, engine, counted
    ):
        """SGLang is told not to ask for token ids, so the tool counts from the
        stream's usage: the twin takes the same decision."""
        from spark_pulse import tools
        from spark_pulse.tools import benchmarking

        run = {"id": "dep-1", "serves": "chat", "engine": engine}
        monkeypatch.setattr(tools.deploy_dispatch, "get_deployment", lambda _id: run)
        record = benchmarking.create_benchmark("dep-1", recipe_id="r")
        benchmarking.execute_benchmark(record["benchmark_id"])

        done = benchmarking.get_benchmark(record["benchmark_id"])
        assert done["results"]["token_counting"] == counted

    def test_simulated_models_differ_in_speed_by_family_and_by_size(self):
        from spark_pulse.mock import benchmarking as mock

        gemma = mock._family_speed("custom-gemma-4-12b", "Gemma 4 12B")[0]
        qwen = mock._family_speed("bundled/qwen3.8-27b", "Qwen3.8-27B")[0]
        small = mock._family_speed("x", "Mystery 8B")[0]
        large = mock._family_speed("x", "Mystery 70B")[0]
        assert len({gemma, qwen, small, large}) == 4
        assert small > large

    def test_a_simulated_failure_ends_as_an_error_with_the_engines_reason(
        self, monkeypatch, _bench_path
    ):
        """What a run whose engine refuses every request leaves: an error that
        says what the engine said, not a completed benchmark of nulls."""
        from spark_pulse.tools import benchmarking

        record = benchmarking.create_benchmark(
            "dep-1", params={"model": "m", "simulate": "failed"}
        )
        benchmarking.execute_benchmark(record["benchmark_id"])

        updated = benchmarking.get_benchmark(record["benchmark_id"])
        assert updated["status"] == "error"
        assert "HTTP 400" in updated["results"]["error"]
        assert benchmark_figures.state_of(updated) == "failed"

    def test_a_simulated_empty_one_is_measured_nothing_not_a_result(
        self, monkeypatch, _bench_path
    ):
        from spark_pulse.tools import benchmarking

        record = benchmarking.create_benchmark(
            "dep-1", recipe_id="r", params={"simulate": "empty"}
        )
        benchmarking.execute_benchmark(record["benchmark_id"])

        updated = benchmarking.get_benchmark(record["benchmark_id"])
        assert updated["status"] == "completed"
        assert benchmark_figures.state_of(updated) == "nothing"
        assert benchmarking.get_latest_by_recipe() == {}

    def test_a_simulated_one_can_stay_measuring_a_third_of_the_way(
        self, monkeypatch, _bench_path
    ):
        """So the page that draws progress can be seen drawing it."""
        from spark_pulse.tools import benchmarking

        record = benchmarking.create_benchmark(
            "dep-1", recipe_id="r", params={"simulate": "measuring"}
        )
        benchmarking.execute_benchmark(record["benchmark_id"])

        updated = benchmarking.get_benchmark(record["benchmark_id"])
        assert updated["status"] == "running"
        assert benchmark_figures.state_of(updated) == "measuring"
        assert benchmark_figures.progress_of(updated) == {"done": 4, "total": 12}

    def test_a_simulated_measuring_one_ends_once_stale_and_frees_its_run(
        self, monkeypatch, _bench_path
    ):
        """It must not hold a simulated run for good: it ends as interrupted,
        can be deleted, and the run can be benchmarked again."""
        from spark_pulse.tools import benchmarking

        record = benchmarking.create_benchmark(
            "dep-1", recipe_id="r", params={"simulate": "measuring"}
        )
        benchmarking.execute_benchmark(record["benchmark_id"])
        with pytest.raises(benchmarking.BenchmarkBusy):
            benchmarking.create_benchmark("dep-1", recipe_id="r")

        bench_file = _bench_path / "benchmarks.json"
        stored = json.loads(bench_file.read_text())
        for b in stored:
            b["started_at"] = _ago(1 / 24)
            b.pop("heartbeat_at", None)
        bench_file.write_text(json.dumps(stored))

        ended = benchmarking.get_benchmark(record["benchmark_id"])
        assert ended["status"] == "error"
        assert "progress" not in ended
        assert benchmark_figures.state_of(ended) == "failed"
        again = benchmarking.create_benchmark("dep-1", recipe_id="r")
        assert again["benchmark_id"] != record["benchmark_id"]

    def test_a_chat_benchmark_completes_in_simulation_without_the_tool(
        self, monkeypatch, _bench_path
    ):
        """Simulation's `tool_status` says the tool is never missing, and the
        router believes it. A chat benchmark that then failed as "llama-benchy
        is not installed" left the simulated Summary with no chat table."""
        # ``None`` in sys.modules makes the import fail whether or not the
        # package is installed; deleting the entry only works where it is not.
        monkeypatch.setitem(sys.modules, "llama_benchy", None)

        from spark_pulse.tools import benchmarking

        assert benchmarking.tool_status()["available"] is True
        record = benchmarking.create_benchmark("dep-1", recipe_id="bundled/qwen3")
        benchmarking.execute_benchmark(record["benchmark_id"])

        updated = benchmarking.get_benchmark(record["benchmark_id"])
        assert updated["status"] == "completed", updated["results"]
        results = updated["results"]
        assert results["kind"] == "chat"
        assert benchmark_figures.headline(results)["value"] > 0
        assert "bundled/qwen3" in benchmarking.get_latest_by_recipe()


# ── list_benchmarks ──────────────────────────────────────────────────────────


class TestListBenchmarks:
    """Test list_benchmarks and related query functions."""

    def test_list_returns_sorted_descending(self, monkeypatch, _bench_path):
        """list_benchmarks returns results sorted by started_at descending."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {"benchmark_id": "b2", "started_at": _DAY2},
                    {"benchmark_id": "b1", "started_at": _DAY1},
                    {"benchmark_id": "b3", "started_at": _DAY3},
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.list_benchmarks()
        ids = [b["benchmark_id"] for b in result]
        assert ids == ["b3", "b2", "b1"]

    def test_list_empty_store(self, monkeypatch, _bench_path):
        """list_benchmarks returns empty list for missing file."""
        from spark_pulse.tools import benchmarking

        assert benchmarking.list_benchmarks() == []

    def test_get_benchmark_by_id(self, monkeypatch, _bench_path):
        """get_benchmark retrieves a single benchmark by ID."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "abc",
                        "deployment_id": "d1",
                        "started_at": _DAY3,
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.get_benchmark("abc")
        assert result is not None
        assert result["deployment_id"] == "d1"

    def test_get_benchmark_not_found(self, monkeypatch, _bench_path):
        """get_benchmark returns None for missing ID."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(json.dumps([]))

        from spark_pulse.tools import benchmarking

        assert benchmarking.get_benchmark("missing") is None

    def test_get_benchmarks_for_recipe(self, monkeypatch, _bench_path):
        """get_benchmarks_for_recipe filters by recipe_id."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_id": "r1",
                        "started_at": _DAY1,
                    },
                    {
                        "benchmark_id": "b2",
                        "recipe_id": "r2",
                        "started_at": _DAY1,
                    },
                    {
                        "benchmark_id": "b3",
                        "recipe_id": "r1",
                        "started_at": _DAY1,
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.get_benchmarks_for_recipe("r1")
        assert len(result) == 2
        assert all(b["recipe_id"] == "r1" for b in result)


# ── get_latest_by_recipe ─────────────────────────────────────────────────────


class TestGetLatestByRecipe:
    """Test latest-by-recipe query functions."""

    def test_get_latest_by_recipe_returns_latest_per_recipe(
        self, monkeypatch, _bench_path
    ):
        """get_latest_by_recipe returns one completed benchmark per recipe."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_id": "r1",
                        "status": "completed",
                        "started_at": _DAY1,
                        "results": _chat(40.0),
                    },
                    {
                        "benchmark_id": "b2",
                        "recipe_id": "r1",
                        "status": "completed",
                        "started_at": _DAY3,
                        "results": _chat(45.0),
                    },
                    {
                        "benchmark_id": "b3",
                        "recipe_id": "r2",
                        "status": "completed",
                        "started_at": _DAY2,
                        "results": _chat(30.0),
                    },
                    # No results — should be skipped
                    {
                        "benchmark_id": "b4",
                        "recipe_id": "r3",
                        "status": "running",
                        "started_at": _DAY3,
                        "results": None,
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.get_latest_by_recipe()
        assert set(result.keys()) == {"r1", "r2"}
        assert result["r1"]["benchmark_id"] == "b2"  # most recent
        assert result["r2"]["benchmark_id"] == "b3"

    def test_get_recipe_latest(self, monkeypatch, _bench_path):
        """get_recipe_latest returns the latest completed benchmark for a recipe."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_id": "r1",
                        "status": "completed",
                        "started_at": _DAY1,
                        "results": {"t": 40},
                    },
                    {
                        "benchmark_id": "b2",
                        "recipe_id": "r1",
                        "status": "completed",
                        "started_at": _DAY3,
                        "results": {"t": 45},
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.get_recipe_latest("r1")
        assert result is not None
        assert result["benchmark_id"] == "b2"

    def test_get_recipe_latest_no_results(self, monkeypatch, _bench_path):
        """get_recipe_latest returns None when no completed benchmarks exist."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_id": "r1",
                        "status": "running",
                        "started_at": _DAY3,
                        "results": None,
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        assert benchmarking.get_recipe_latest("r1") is None


# ── compare_runs ─────────────────────────────────────────────────────────────


class TestCompareRuns:
    """Test the compare_runs function."""

    def test_compare_returns_differences(self, monkeypatch, _bench_path):
        """compare_runs returns values and pairwise differences."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_name": "m1",
                        "status": "completed",
                        "started_at": _DAY3,
                        "results": _chat(40.0),
                    },
                    {
                        "benchmark_id": "b2",
                        "recipe_name": "m2",
                        "status": "completed",
                        "started_at": _DAY3_LATER,
                        "results": _chat(50.0),
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.compare_runs(["b1", "b2"])
        assert result is not None
        assert set(result["run_ids"]) == {"b1", "b2"}
        assert result["base"] == "b1"
        speed = next(
            f
            for g in result["groups"]
            for f in g["figures"]
            if f["key"] == "single_user_tps"
        )
        assert speed["values"]["b1"]["value"] == 40.0
        assert speed["values"]["b2"]["value"] == 50.0
        # b2 against the base b1: 25% more, and more tokens a second is better.
        assert speed["values"]["b2"]["percent"] == 25.0
        assert speed["values"]["b2"]["verdict"] == "better"

    def test_compare_missing_run_id(self, monkeypatch, _bench_path):
        """compare_runs returns None when any run_id is not found."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_name": "m1",
                        "started_at": _DAY3,
                        "results": {"throughput": 40.0},
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        assert benchmarking.compare_runs(["b1", "missing"]) is None

    def test_compare_run_without_results(self, monkeypatch, _bench_path):
        """compare_runs refuses, in words, a run with no results to set beside."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_name": "m1",
                        "started_at": _DAY3,
                        "results": {"throughput": 40.0},
                    },
                    {
                        "benchmark_id": "b2",
                        "recipe_name": "m2",
                        "started_at": _DAY3_LATER,
                        "results": None,
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        with pytest.raises(ValueError, match="nothing to compare"):
            benchmarking.compare_runs(["b1", "b2"])

    def test_compare_single_run(self, monkeypatch, _bench_path):
        """compare_runs returns None for a single run."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "b1",
                        "recipe_name": "m1",
                        "started_at": _DAY3,
                        "results": {"throughput": 40.0},
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        assert benchmarking.compare_runs(["b1"]) is None


# ── get_baseline_comparison ──────────────────────────────────────────────────


class TestDeleteBenchmark:
    """The simulated twin of the real delete, same signature, same answers."""

    def test_delete_removes_the_record(self, monkeypatch, _bench_path):
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {"benchmark_id": "keep", "started_at": _DAY1},
                    {"benchmark_id": "drop", "started_at": _DAY2},
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        assert benchmarking.delete_benchmark("drop") is True
        assert [b["benchmark_id"] for b in benchmarking.list_benchmarks()] == ["keep"]
        assert benchmarking.get_benchmark("drop") is None

    def test_deleting_what_is_not_there_says_so(self, monkeypatch, _bench_path):
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps([{"benchmark_id": "keep", "started_at": _DAY1}])
        )

        from spark_pulse.tools import benchmarking

        assert benchmarking.delete_benchmark("never-existed") is False
        assert [b["benchmark_id"] for b in benchmarking.list_benchmarks()] == ["keep"]


# ── _purge_expired ───────────────────────────────────────────────────────────


class TestPurgeExpired:
    """Test the _purge_expired function."""

    def test_purge_removes_old_records(self, monkeypatch, _bench_path):
        """_purge_expired removes records older than retention days."""
        bench_file = _bench_path / "benchmarks.json"
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "old",
                        "started_at": _LONG_AGO,  # well over 90 days ago
                        "results": {"throughput": 40.0},
                    },
                    {
                        "benchmark_id": "new",
                        "started_at": _DAY3,
                        "results": {"throughput": 50.0},
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.list_benchmarks()
        assert len(result) == 1
        assert result[0]["benchmark_id"] == "new"

    def test_purge_keeps_recent_records(self, monkeypatch, _bench_path):
        """_purge_expired keeps records within retention window."""
        bench_file = _bench_path / "benchmarks.json"
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        bench_file.write_text(
            json.dumps(
                [
                    {
                        "benchmark_id": "recent",
                        "started_at": recent,
                        "results": {"throughput": 40.0},
                    },
                ]
            )
        )

        from spark_pulse.tools import benchmarking

        result = benchmarking.list_benchmarks()
        assert len(result) == 1
