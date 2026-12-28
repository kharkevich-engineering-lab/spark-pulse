"""Unit tests for the REAL ``spark_pulse.tools.benchmarking`` module.

pytest-env forces ``SIMULATION_MODE=1``, so ``from spark_pulse.tools import
benchmarking`` (and every ``mock.patch("spark_pulse.tools.benchmarking...")``
string target) resolves to ``spark_pulse/mock/benchmarking.py``.  This module
therefore imports the real submodule explicitly and patches it through the
module *object*, never through a dotted string.

Importing the real submodule rebinds ``spark_pulse.tools.benchmarking`` for the
rest of the process, which would silently re-point every other test module at
the real store, so the package attribute is restored immediately below and
re-asserted by an autouse fixture.

Usage:
    pytest tests/test_tools_benchmarking_real.py -v
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from filelock import FileLock
from sqlalchemy import event

import spark_pulse.tools as tools_pkg
from spark_pulse.tools import benchmark_figures

# ── Import the real module without disturbing the simulation-mode binding ────

_SIM_BENCHMARKING = tools_pkg.benchmarking

benchmarking = importlib.import_module("spark_pulse.tools.benchmarking")

# Put the package attribute back the way ``tools/__init__`` left it.  The
# sys.modules entry stays (harmless, and it keeps coverage able to resolve the
# module by name); attribute lookup is what monkeypatch/mock.patch resolve
# against, and that is what other test modules rely on.
tools_pkg.benchmarking = _SIM_BENCHMARKING

assert benchmarking.__name__ == "spark_pulse.tools.benchmarking"
assert benchmarking.__file__.endswith("spark_pulse/tools/benchmarking.py")
assert benchmarking is not _SIM_BENCHMARKING


@pytest.fixture(autouse=True)
def _keep_simulation_binding():
    """Guarantee ``tools.benchmarking`` still resolves to the mock afterwards."""
    yield
    tools_pkg.benchmarking = _SIM_BENCHMARKING


# ── Fixtures ─────────────────────────────────────────────────────────────────


def _iso(days_ago: float) -> str:
    """An ISO-8601 UTC timestamp ``days_ago`` days before now."""
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


NOW = _iso(0)
YESTERDAY = _iso(1)
LAST_WEEK = _iso(7)
EXPIRED = _iso(120)  # outside the 90-day retention window


def _chat(speed: float = 40.0, **extra) -> dict:
    """Stored chat results: the per-test table, which is all that is stored."""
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
                "peak_tps": speed * 1.1,
                "ttft_ms": 400.0,
            }
        ],
        **extra,
    }


def _record(bid: str, **overrides) -> dict:
    """A complete benchmark record, shaped exactly like create_benchmark's."""
    rec = {
        "benchmark_id": bid,
        "deployment_id": "dep-1",
        "recipe_id": "qwen3-30b",
        "recipe_name": "Qwen3 30B",
        "status": "completed",
        "started_at": YESTERDAY,
        "completed_at": NOW,
        "params": {},
        "results": _chat(),
    }
    rec.update(overrides)
    return rec


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """Point the real module's on-disk store (and its file lock) at tmp_path."""
    path = tmp_path / "benchmarks.json"
    monkeypatch.setattr(benchmarking, "_BENCHMARKS_PATH", path)
    monkeypatch.setattr(
        benchmarking, "_BENCHMARKS_LOCK", FileLock(f"{path}.lock", timeout=5)
    )
    benchmarking._reset_cache()
    yield path
    benchmarking._reset_cache()


def _seed(path, records: list[dict]) -> None:
    """Put records straight into the store and drop the in-memory cache."""
    del path  # kept so callers still scope state to their fixture
    benchmarking._save(records)
    benchmarking._reset_cache()


def _on_disk(path) -> list[dict]:
    del path  # kept so callers still scope state to their fixture
    return benchmarking._load()


@contextmanager
def _rows_written():
    """Collect the INSERT/UPDATE/DELETE statements the block sends to ``benchmarks``.

    The difference between a whole-set save and a per-row write is invisible in
    the data — both leave the store correct — and visible only in how much of
    the table was rewritten to get there. Counting statements is the only way
    to assert the property the per-row path exists for.
    """
    from spark_pulse.db import engine

    statements: list[str] = []

    def _watch(conn, cursor, statement, parameters, context, executemany):
        head = statement.strip().split(maxsplit=1)[0].upper()
        if head in ("INSERT", "UPDATE", "DELETE") and "benchmarks" in statement:
            statements.append(statement)

    live = engine()
    event.listen(live, "before_cursor_execute", _watch)
    try:
        yield statements
    finally:
        event.remove(live, "before_cursor_execute", _watch)


class _FakeBenchy:
    """Stand-in for the llama_benchy package — records how it was called."""

    def __init__(self, result=None, exc: Exception | None = None):
        self.result = result if result is not None else {"throughput": 51.5}
        self.exc = exc
        self.calls: list[dict] = []

    def run(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return self.result


@pytest.fixture()
def benchy(monkeypatch):
    """Install a fake llama_benchy in sys.modules; return it for assertions."""

    def _install(result=None, exc: Exception | None = None) -> _FakeBenchy:
        fake = _FakeBenchy(result, exc)
        monkeypatch.setitem(sys.modules, "llama_benchy", fake)
        return fake

    return _install


def _benchy_report(**overrides) -> dict:
    """A llama-benchy 0.4 JSON report, shaped exactly as the tool writes it."""
    stat = lambda mean: {"mean": mean, "std": 1.0, "values": [mean]}  # noqa: E731
    report = {
        "version": "0.4.0",
        "timestamp": "2026-09-17 14:38:22Z",
        "latency_mode": "api",
        "latency_ms": 2.5799,
        "model": "RadixArk/Qwen3.8-27B-NVFP4",
        "prefix_caching_enabled": False,
        "max_concurrency": 1,
        "benchmarks": [
            {
                "concurrency": 1,
                "context_size": 0,
                "prompt_size": 512,
                "response_size": 64,
                "is_context_prefill_phase": False,
                "pp_throughput": stat(1293.59),
                "tg_throughput": stat(63.56),
                "peak_throughput": stat(68.91),
                "ttfr": stat(400.57),
                "e2e_ttft": stat(400.57),
                "throughput_over_time": [[0.0, 10.0]],
                "requests_throughput_over_time": [[0.0, 1.0]],
            }
        ],
    }
    report.update(overrides)
    return report


class _FakeBenchyRun:
    """Stand-in for ``subprocess.run`` launching ``python -m llama_benchy``.

    Records the argv, writes the report to the ``--save-result`` path the way
    the real tool does, and answers with the exit code it was given.
    """

    def __init__(self, report=None, returncode=0, stderr="", exc=None, stdout=""):
        self.report = report if report is not None else _benchy_report()
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        self.exc = exc
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **_kwargs):
        import json as _json
        import subprocess as _subprocess

        self.calls.append(list(cmd))
        if self.exc is not None:
            raise self.exc
        if self.returncode == 0:
            out = cmd[cmd.index("--save-result") + 1]
            with open(out, "w", encoding="utf-8") as fh:
                _json.dump(self.report, fh)
        return _subprocess.CompletedProcess(
            cmd, self.returncode, stdout=self.stdout, stderr=self.stderr
        )

    def popen(self):
        """The same answer, as a ``subprocess.Popen`` the tool is started with."""
        fake = self

        class _Process:
            def __init__(self, cmd, **kwargs):
                self.done = fake(cmd, **kwargs)
                self.returncode = self.done.returncode

            def communicate(self, timeout=None):
                return self.done.stdout, self.done.stderr

        return _Process


@pytest.fixture()
def benchy_run(monkeypatch, benchy):
    """A present llama_benchy package plus a fake subprocess launch of it."""

    def _install(**kw) -> _FakeBenchyRun:
        benchy()  # the import that checks the package is installed succeeds
        fake = _FakeBenchyRun(**kw)
        monkeypatch.setattr(benchmarking.subprocess, "Popen", fake.popen())
        # No test asks the hub.
        monkeypatch.setattr(benchmarking, "_tokenizer_repo", lambda model: "")
        return fake

    return _install


def _argv_value(cmd: list[str], flag: str) -> str:
    return cmd[cmd.index(flag) + 1]


def _argv_list(cmd: list[str], flag: str) -> list[str]:
    out: list[str] = []
    for item in cmd[cmd.index(flag) + 1 :]:
        if item.startswith("--"):
            break
        out.append(item)
    return out


class TestTokenizerRepo:
    """A GGUF repository with no tokenizer broke every benchmark of its runs."""

    @staticmethod
    def _hub(monkeypatch, files, base):
        from types import SimpleNamespace

        import huggingface_hub

        info = SimpleNamespace(
            siblings=[SimpleNamespace(rfilename=f) for f in files],
            card_data=SimpleNamespace(base_model=base),
        )
        monkeypatch.setattr(
            huggingface_hub.HfApi, "model_info", lambda self, *a, **k: info
        )

    @pytest.mark.parametrize(
        ("files", "base", "expected"),
        [
            (["m-Q4_K_M.gguf", "config.json"], "org/base", "org/base"),
            (["m-Q4_K_M.gguf"], ["org/base", "org/other"], "org/base"),
            (["m-Q4_K_M.gguf"], None, ""),
            (["m-Q4_K_M.gguf", "tokenizer.json"], "org/base", ""),
            (["model.safetensors"], "org/base", ""),
        ],
    )
    def test_a_gguf_repository_without_one_names_its_base(
        self, monkeypatch, files, base, expected
    ):
        self._hub(monkeypatch, files, base)
        assert benchmarking._tokenizer_repo("org/m-GGUF") == expected

    def test_a_hub_that_does_not_answer_leaves_it_to_the_tool(self, monkeypatch):
        import huggingface_hub

        def refuse(self, *a, **k):
            raise OSError("offline")

        monkeypatch.setattr(huggingface_hub.HfApi, "model_info", refuse)
        assert benchmarking._tokenizer_repo("org/m-GGUF") == ""

    def test_the_tool_is_given_it(self):
        params = {"model": "org/m-GGUF", "tokenizer": "org/base"}
        cmd = benchmarking._benchy_command("http://x/v1", "/tmp/o.json", params)
        assert _argv_value(cmd, "--model") == "org/m-GGUF"
        assert _argv_value(cmd, "--tokenizer") == "org/base"
        cmd = benchmarking._benchy_command("http://x/v1", "/tmp/o", {"model": "a/b"})
        assert "--tokenizer" not in cmd


# ── create_benchmark ─────────────────────────────────────────────────────────


class TestCreateBenchmark:
    def test_persists_a_running_record_with_the_supplied_metadata(self, store):
        record = benchmarking.create_benchmark(
            deployment_id="dep-42",
            params={"port": 8001, "model": "qwen"},
            recipe_id="qwen3-30b",
            recipe_name="Qwen3 30B",
        )

        assert record["status"] == "running"
        assert record["deployment_id"] == "dep-42"
        assert record["recipe_id"] == "qwen3-30b"
        assert record["recipe_name"] == "Qwen3 30B"
        assert record["params"] == {"port": 8001, "model": "qwen"}
        assert record["results"] is None
        assert record["completed_at"] is None
        # started_at is a parseable UTC timestamp
        assert datetime.fromisoformat(record["started_at"]).tzinfo is not None

        assert _on_disk(store) == [record]

    def test_generates_a_unique_id_and_adds_to_the_existing_records(self, store):
        """As a set: row order is not part of what the store promises.

        ``_load`` orders by id so both backends answer the same way, which is
        not insertion order and was never guaranteed to be. What ordering
        callers see is ``list_benchmarks``', and that sorts by ``started_at``.
        """
        _seed(store, [_record("old-1")])

        first = benchmarking.create_benchmark("dep-1")
        second = benchmarking.create_benchmark("dep-2")

        assert first["benchmark_id"] != second["benchmark_id"]
        ids = {b["benchmark_id"] for b in _on_disk(store)}
        assert ids == {"old-1", first["benchmark_id"], second["benchmark_id"]}

    def test_defaults_params_to_an_empty_dict(self, store):
        assert benchmarking.create_benchmark("dep-1")["params"] == {}

    def test_new_record_is_visible_immediately_through_get_benchmark(self, store):
        """Regression: a warm cache used to hide records created after it loaded.

        ``_atomic_benchmarks`` marks the cache dirty after every write; without
        that, POST /api/benchmarks followed by GET /api/benchmarks/{id} 404s.
        """
        benchmarking.list_benchmarks()  # warms the cache

        record = benchmarking.create_benchmark("dep-1", recipe_id="r1")

        assert benchmarking.get_benchmark(record["benchmark_id"]) == record
        assert benchmarking.get_benchmarks_for_recipe("r1") == [record]


# ── execute_benchmark ────────────────────────────────────────────────────────


def _failed_report() -> dict:
    """What llama-benchy writes, and exits 0 with, when every request failed."""
    report = _benchy_report()
    for entry in report["benchmarks"]:
        for key in (
            "pp_throughput",
            "tg_throughput",
            "peak_throughput",
            "ttfr",
            "e2e_ttft",
        ):
            entry[key] = None
    return report


class TestSglangAndEmptyResults:
    """llama-benchy 0.4.0 sends return_token_ids with every streamed request and
    SGLang answers 400, which the tool reports on stdout and still exits 0."""

    def _run(self, monkeypatch, engine):
        monkeypatch.setattr(
            tools_pkg.deploy_dispatch,
            "get_deployment",
            lambda _id: {
                "id": "dep-1",
                "port": 8000,
                "engine": engine,
                "node_count": 2,
            },
        )

    def test_sglang_is_told_not_to_send_token_ids_as_a_json_false(
        self, store, benchy_run, monkeypatch
    ):
        fake = benchy_run()
        self._run(monkeypatch, "sglang")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        # Lower case: the tool parses the value as JSON, and `False` would reach
        # the engine as the string "False".
        assert _argv_value(cmd, "--extra-body") == "return_token_ids=false"

    def test_the_variant_engines_of_sglang_get_it_too(self):
        cmd = benchmarking._benchy_command(
            "http://x/v1", "/o", {}, engine="sglang-clef"
        )

        assert "return_token_ids=false" in cmd

    @pytest.mark.parametrize("engine", ["vllm", "llama-cpp", ""])
    def test_other_engines_keep_the_token_ids_the_tool_asks_for(self, engine):
        cmd = benchmarking._benchy_command("http://x/v1", "/o", {}, engine=engine)

        assert "--extra-body" not in cmd

    def test_the_tool_is_asked_to_report_progress(self):
        cmd = benchmarking._benchy_command(
            "http://x/v1", "/o", {}, progress_path="/tmp/p.jsonl"
        )

        assert _argv_value(cmd, "--emit-progress") == "/tmp/p.jsonl"
        assert "--emit-progress" not in benchmarking._benchy_command("u", "/o", {})

    def test_every_request_failed_is_an_error_with_the_engines_reason(
        self, store, benchy_run, monkeypatch
    ):
        benchy_run(
            report=_failed_report(),
            stdout="Warming up...\nHTTP 400: return_token_ids is not allowed\nDone\n",
        )
        self._run(monkeypatch, "vllm")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        stored = _on_disk(store)[0]
        assert stored["status"] == "error"
        assert "nothing was measured" in stored["results"]["error"]
        assert "HTTP 400: return_token_ids is not allowed" in stored["results"]["error"]

    def test_with_no_reason_printed_it_still_says_nothing_was_measured(
        self, store, benchy_run
    ):
        benchy_run(report=_failed_report())
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        error = _on_disk(store)[0]["results"]["error"]
        assert error.endswith("no request returned a reading")

    def test_the_reason_is_read_off_the_progress_events_first(self):
        events = [
            {"type": "request_end", "error": ""},
            {"type": "request_end", "error": "HTTP 400: bad field"},
        ]

        assert (
            benchmarking._failure_reason("HTTP 500: other", events)
            == "HTTP 400: bad field"
        )
        assert benchmarking._failure_reason(
            "noise\nWarmup failed: HTTP 400: x", []
        ) == ("Warmup failed: HTTP 400: x")

    def test_how_tokens_were_counted_is_kept_from_the_warning_the_tool_printed(
        self, store, benchy_run
    ):
        benchy_run(
            stdout="  No complete token_ids in response, using stream usage token count\n"
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        assert _on_disk(store)[0]["results"]["token_counting"] == "usage"
        assert benchmarking._token_counting("") == "token_ids"
        assert benchmarking._token_counting("assuming 1 token per chunk") == "chunks"
        assert benchmarking._token_counting("using local tokenization") == "tokenizer"

    def test_the_result_says_what_the_run_was(self, store, benchy_run, monkeypatch):
        benchy_run()
        self._run(monkeypatch, "vllm")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _on_disk(store)[0]["results"]
        assert (results["engine"], results["node_count"]) == ("vllm", 2)


class TestProgress:
    def test_the_requests_a_run_sends_are_its_total(self):
        assert (
            benchmarking._planned_requests({}) == 1 * 2 * 1 * 5 * 3
        )  # 2 pp, users 1+4
        params = {
            "pp": [512],
            "tg": [64, 128],
            "depth": [0, 4096],
            "concurrency": [1, 2],
            "runs": 2,
        }
        assert benchmarking._planned_requests(params) == 2 * 1 * 2 * 3 * 2

    def test_events_are_read_and_a_half_written_line_is_skipped(self, tmp_path):
        path = tmp_path / "p.jsonl"
        path.write_text(
            '{"type":"request_end"}\n{"type":"requ\n[1]\n{"type":"header"}\n'
        )

        assert [e["type"] for e in benchmarking._progress_events(str(path))] == [
            "request_end",
            "header",
        ]
        assert benchmarking._progress_events(str(tmp_path / "missing")) == []

    def test_a_running_record_says_how_far_it_is_and_a_finished_one_is_left_alone(
        self, store
    ):
        record = benchmarking.create_benchmark("dep-1")
        benchmarking._set_progress(record["benchmark_id"], 4, 30)

        assert benchmarking.get_benchmark(record["benchmark_id"])["progress"] == {
            "done": 4,
            "total": 30,
        }
        with benchmarking._transaction():
            done = benchmarking._get_row(record["benchmark_id"])
            done["status"] = "completed"
            benchmarking._upsert_row(done)
            benchmarking._cache_put(done)
        benchmarking._set_progress(record["benchmark_id"], 30, 30)
        assert (
            benchmarking.get_benchmark(record["benchmark_id"])["progress"]["done"] == 4
        )

    def test_a_finished_or_interrupted_one_keeps_no_progress(
        self, store, benchy_run, monkeypatch
    ):
        benchy_run()
        record = benchmarking.create_benchmark("dep-1")
        benchmarking._set_progress(record["benchmark_id"], 4, 30)
        benchmarking.execute_benchmark(record["benchmark_id"])
        assert "progress" not in benchmarking.get_benchmark(record["benchmark_id"])

        stale = _record("gone", status="running", progress={"done": 1, "total": 9})
        stale["started_at"] = "2020-01-01T00:00:00+00:00"
        _seed(store, [stale])
        assert benchmarking.sweep_interrupted() == 1
        assert "progress" not in benchmarking.get_benchmark("gone")

    def test_the_watcher_counts_the_requests_the_tool_has_ended(
        self, store, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(benchmarking, "PROGRESS_SECONDS", 0.01)
        record = benchmarking.create_benchmark("dep-1")
        path = tmp_path / "p.jsonl"
        path.write_text(
            '{"type":"request_end"}\n{"type":"request_end"}\n{"type":"tokens"}\n'
        )

        with benchmarking._ProgressWatcher(record["benchmark_id"], str(path), 12):
            for _ in range(200):
                if benchmarking.get_benchmark(record["benchmark_id"]).get("progress"):
                    break
                threading.Event().wait(0.01)

        assert benchmarking.get_benchmark(record["benchmark_id"])["progress"] == {
            "done": 2,
            "total": 12,
        }


class TestExecuteBenchmark:
    def test_runs_llama_benchy_with_the_recorded_params_and_stores_results(
        self, store, benchy_run
    ):
        fake = benchy_run()
        record = benchmarking.create_benchmark(
            "dep-1",
            params={
                "port": 8003,
                "model": "Qwen/Qwen3-30B",
                "pp": [256],
                "tg": [32],
                "runs": 1,
                "concurrency": [1],
            },
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        # The tool is run as a module of this interpreter, never as a console
        # script the service's PATH would not find.
        assert cmd[:3] == [sys.executable, "-m", "llama_benchy"]
        assert _argv_value(cmd, "--base-url") == "http://127.0.0.1:8003/v1"
        assert _argv_value(cmd, "--model") == "Qwen/Qwen3-30B"
        assert _argv_value(cmd, "--format") == "json"
        assert "--skip-coherence" in cmd
        assert _argv_value(cmd, "--runs") == "1"
        assert _argv_list(cmd, "--pp") == ["256"]
        assert _argv_list(cmd, "--tg") == ["32"]
        assert _argv_list(cmd, "--concurrency") == ["1"]

        stored = _on_disk(store)[0]
        assert stored["status"] == "completed"
        assert stored["completed_at"] is not None
        results = stored["results"]
        # What is stored is the per-test table, flattened from the report; the
        # headline is read off it, never stored as an average.
        assert results["tool"] == "llama-benchy"
        assert results["tool_version"] == "0.4.0"
        for averaged in ("throughput", "prefill_speed", "ttft_ms", "latency_ms"):
            assert averaged not in results
        assert results["token_counting"] == "token_ids"
        assert results["tests"][0]["tg_tps"] == 63.56
        assert results["tests"][0]["prompt_size"] == 512
        # The report is kept, minus the per-run time series.
        assert results["raw"]["version"] == "0.4.0"
        assert "throughput_over_time" not in results["raw"]["benchmarks"][0]
        assert "tg_throughput" in results["raw"]["benchmarks"][0]
        # and the update is visible through the read API, not just on disk
        assert benchmarking.get_benchmark(record["benchmark_id"])["status"] == (
            "completed"
        )

    def test_falls_back_to_the_defaults_and_the_deployments_port(
        self, store, benchy_run
    ):
        fake = benchy_run()
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        # No deployment is registered as dep-1 here, so the port default holds
        # and no model is named — llama-benchy auto-detects it from the endpoint.
        assert _argv_value(cmd, "--base-url") == "http://127.0.0.1:8000/v1"
        assert "--model" not in cmd
        assert _argv_list(cmd, "--pp") == ["512", "2048"]
        assert _argv_list(cmd, "--tg") == ["128"]
        assert _argv_value(cmd, "--runs") == "3"
        assert _argv_list(cmd, "--concurrency") == ["1", "4"]

    def test_a_run_on_a_peer_is_driven_at_the_peers_address(
        self, store, benchy_run, monkeypatch
    ):
        """Rank zero serves the API on its own node. Driven on loopback, a run
        on a peer measured whatever held the same port on the control node."""
        fake = benchy_run()
        monkeypatch.setattr(
            tools_pkg.deploy_dispatch,
            "get_deployment",
            lambda _id: {
                "id": "dep-1",
                "port": 8001,
                "model": "Qwen/Qwen3-30B",
                "nodes": ["10.0.0.11"],
                "ranks": [{"rank": 0, "node": "10.0.0.11", "is_head": True}],
            },
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        assert _argv_value(cmd, "--base-url") == "http://10.0.0.11:8001/v1"

    def test_the_request_names_the_run_as_its_server_answers_to_it(
        self, store, benchy_run, monkeypatch
    ):
        """A recipe that sets `--served-model-name` is served under that name
        only: asked for the repository id, vLLM answers 404 and nothing runs."""
        fake = benchy_run()
        monkeypatch.setattr(
            tools_pkg.deploy_dispatch,
            "get_deployment",
            lambda _id: {
                "id": "dep-1",
                "port": 8001,
                "model": "Qwen/Qwen3-30B",
                "served_model": "qwen3-30b-fast",
            },
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        assert _argv_value(cmd, "--model") == "Qwen/Qwen3-30B"
        assert _argv_value(cmd, "--served-model-name") == "qwen3-30b-fast"

    def test_a_run_served_under_its_repository_id_names_it_once(
        self, store, benchy_run, monkeypatch
    ):
        fake = benchy_run()
        monkeypatch.setattr(
            tools_pkg.deploy_dispatch,
            "get_deployment",
            lambda _id: {
                "id": "dep-1",
                "port": 8001,
                "model": "Qwen/Qwen3-30B",
                "served_model": "Qwen/Qwen3-30B",
            },
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        assert "--served-model-name" not in cmd

    def test_a_run_on_this_machine_is_still_driven_on_loopback(
        self, store, benchy_run, monkeypatch
    ):
        fake = benchy_run()
        monkeypatch.setattr(
            tools_pkg.deploy_dispatch,
            "get_deployment",
            lambda _id: {
                "id": "dep-1",
                "port": 8001,
                "nodes": None,
                "ranks": [{"rank": 0, "node": "", "is_head": True}],
            },
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        (cmd,) = fake.calls
        assert _argv_value(cmd, "--base-url") == "http://127.0.0.1:8001/v1"

    def test_the_summary_excludes_context_prefill_phases(self, store, benchy_run):
        prefill = {
            "concurrency": 1,
            "context_size": 4096,
            "prompt_size": 4096,
            "response_size": 1,
            "is_context_prefill_phase": True,
            "pp_throughput": {"mean": 5000.0, "std": 0, "values": [5000.0]},
            "tg_throughput": {"mean": 1.0, "std": 0, "values": [1.0]},
            "peak_throughput": {"mean": 1.0, "std": 0, "values": [1.0]},
            "e2e_ttft": {"mean": 900.0, "std": 0, "values": [900.0]},
        }
        report = _benchy_report()
        report["benchmarks"].insert(0, prefill)
        benchy_run(report=report)
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _on_disk(store)[0]["results"]
        # The prefill phase is listed but the headline is read from the others.
        assert len(results["tests"]) == 2 and results["tests"][0]["prefill_phase"]
        head = benchmark_figures.headline(results)
        assert head["value"] == 63.56
        assert head["condition"] == {"users": 1, "context_tokens": 512}

    def test_records_an_error_when_llama_benchy_is_not_installed(
        self, store, monkeypatch
    ):
        # ``None`` in sys.modules makes ``import llama_benchy`` raise ImportError.
        monkeypatch.setitem(sys.modules, "llama_benchy", None)
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        stored = _on_disk(store)[0]
        assert stored["status"] == "error"
        assert "llama-benchy is not installed" in stored["results"]["error"]
        assert "spark-pulse[benchmarking]" in stored["results"]["error"]
        assert stored["completed_at"] is not None

    def test_records_an_error_when_the_tool_exits_non_zero(self, store, benchy_run):
        benchy_run(returncode=2, stderr="ConnectionError: connection refused\n")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        stored = _on_disk(store)[0]
        assert stored["status"] == "error"
        assert "exited 2" in stored["results"]["error"]
        assert "connection refused" in stored["results"]["error"]

    def test_the_reason_the_tool_printed_on_stdout_is_in_the_error(
        self, store, benchy_run
    ):
        """vLLM answered 404 for a model name it does not serve; the tool said
        so on stdout and its libraries warned on stderr. With the end of
        stderr alone, every failed benchmark on the cluster read as a
        deprecation warning."""
        benchy_run(
            returncode=1,
            stdout="Testing model\nError: 404 The model `org/repo` does not exist.\n",
            stderr="DeprecationWarning: pkg_resources is deprecated\n",
        )
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        error = _on_disk(store)[0]["results"]["error"]
        assert "exited 1" in error
        assert "404 The model `org/repo` does not exist." in error
        # Both streams, the tool's own words first.
        assert error.index("404") < error.index("DeprecationWarning")

    def test_a_tool_that_printed_nothing_still_says_how_it_ended(
        self, store, benchy_run
    ):
        benchy_run(returncode=137)
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        stored = _on_disk(store)[0]
        assert stored["status"] == "error"
        assert "exited 137" in stored["results"]["error"]

    def test_a_tool_that_outlives_its_timeout_is_an_error_that_says_how_long(
        self, store, benchy_run
    ):
        import subprocess

        fake = benchy_run(exc=subprocess.TimeoutExpired(cmd="llama_benchy", timeout=90))
        record = benchmarking.create_benchmark("dep-1", params={"timeout": 90})

        benchmarking.execute_benchmark(record["benchmark_id"])

        stored = _on_disk(store)[0]
        assert len(fake.calls) == 1
        assert stored["status"] == "error"
        assert stored["results"]["error"] == "llama-benchy did not finish within 90s"
        assert stored["completed_at"] is not None

    def test_propagates_keyboard_interrupt_and_leaves_the_record_running(
        self, store, benchy_run
    ):
        benchy_run(exc=KeyboardInterrupt())
        record = benchmarking.create_benchmark("dep-1")

        with pytest.raises(KeyboardInterrupt):
            benchmarking.execute_benchmark(record["benchmark_id"])

        assert _on_disk(store)[0]["status"] == "running"

    def test_unknown_id_is_a_no_op(self, store, benchy):
        fake = benchy()
        _seed(store, [_record("known")])

        benchmarking.execute_benchmark("does-not-exist")

        assert fake.calls == []
        assert _on_disk(store) == [_record("known")]


# ── list / get ───────────────────────────────────────────────────────────────


class TestListAndGet:
    def test_lists_newest_first(self, store):
        _seed(
            store,
            [
                _record("b-old", started_at=LAST_WEEK),
                _record("b-new", started_at=NOW),
                _record("b-mid", started_at=YESTERDAY),
            ],
        )

        assert [b["benchmark_id"] for b in benchmarking.list_benchmarks()] == [
            "b-new",
            "b-mid",
            "b-old",
        ]

    def test_hides_records_older_than_the_retention_window(self, store):
        _seed(
            store,
            [
                _record("fresh", started_at=YESTERDAY),
                _record("stale", started_at=EXPIRED),
            ],
        )

        listed = benchmarking.list_benchmarks()

        assert [b["benchmark_id"] for b in listed] == ["fresh"]
        # the purge also drops it from the cache the point reads go through
        assert benchmarking.get_benchmark("stale") is None

    def test_retention_window_is_configurable(self, store, monkeypatch):
        monkeypatch.setattr(benchmarking, "_RETENTION_DAYS", 3)
        _seed(
            store,
            [
                _record("fresh", started_at=YESTERDAY),
                _record("old", started_at=LAST_WEEK),
            ],
        )

        assert [b["benchmark_id"] for b in benchmarking.list_benchmarks()] == ["fresh"]

    def test_returns_empty_when_the_store_does_not_exist(self, store):
        assert not store.exists()
        assert benchmarking.list_benchmarks() == []
        assert benchmarking.get_benchmark("anything") is None

    def test_survives_a_corrupt_store_file(self, store):
        store.write_text("{not json")
        benchmarking._reset_cache()

        assert benchmarking.list_benchmarks() == []

    def test_get_benchmark_returns_the_record_or_none(self, store):
        _seed(store, [_record("b-1")])

        assert benchmarking.get_benchmark("b-1")["deployment_id"] == "dep-1"
        assert benchmarking.get_benchmark("nope") is None

    def test_get_benchmarks_for_recipe_filters_by_recipe_id(self, store):
        _seed(
            store,
            [
                _record("a", recipe_id="r1"),
                _record("b", recipe_id="r2"),
                _record("c", recipe_id="r1"),
            ],
        )

        got = {b["benchmark_id"] for b in benchmarking.get_benchmarks_for_recipe("r1")}

        assert got == {"a", "c"}
        assert benchmarking.get_benchmarks_for_recipe("unknown") == []


# ── latest-completed lookups ─────────────────────────────────────────────────


class TestLatestLookups:
    def test_get_recipe_latest_picks_the_newest_completed_run_with_results(self, store):
        _seed(
            store,
            [
                _record("old-done", recipe_id="r1", started_at=LAST_WEEK),
                _record(
                    "newer-running",
                    recipe_id="r1",
                    status="running",
                    results=None,
                    started_at=YESTERDAY,
                ),
                _record(
                    "newest-error",
                    recipe_id="r1",
                    status="error",
                    results={"error": "boom"},
                    started_at=NOW,
                ),
                _record("mid-done", recipe_id="r1", started_at=_iso(2)),
            ],
        )

        assert benchmarking.get_recipe_latest("r1")["benchmark_id"] == "mid-done"

    def test_get_recipe_latest_returns_none_without_a_completed_run(self, store):
        _seed(
            store, [_record("running", recipe_id="r1", status="running", results=None)]
        )

        assert benchmarking.get_recipe_latest("r1") is None
        assert benchmarking.get_recipe_latest("no-such-recipe") is None

    def test_get_latest_by_recipe_keys_the_newest_completed_run_per_recipe(self, store):
        _seed(
            store,
            [
                _record("r1-old", recipe_id="r1", started_at=LAST_WEEK),
                _record("r1-new", recipe_id="r1", started_at=NOW),
                _record("r2-only", recipe_id="r2", started_at=LAST_WEEK),
                _record("r3-running", recipe_id="r3", status="running", results=None),
                _record("r4-no-results", recipe_id="r4", results=None),
                _record(
                    "r5-failed",
                    recipe_id="r5",
                    status="error",
                    results={"error": "boom"},
                ),
                _record("no-recipe", recipe_id="", started_at=NOW),
            ],
        )

        latest = benchmarking.get_latest_by_recipe()

        assert set(latest) == {"r1", "r2"}
        assert latest["r1"]["benchmark_id"] == "r1-new"
        assert latest["r2"]["benchmark_id"] == "r2-only"

    def test_a_benchmark_that_measured_nothing_is_never_the_latest(self, store):
        empty = {"tests": [{"concurrency": 1, "tg_tps": None, "ttft_ms": None}]}
        _seed(
            store,
            [
                _record("measured", recipe_id="r1", started_at=LAST_WEEK),
                _record("nothing", recipe_id="r1", started_at=NOW, results=empty),
                _record("only-nothing", recipe_id="r2", results=empty),
            ],
        )

        assert benchmarking.get_recipe_latest("r1")["benchmark_id"] == "measured"
        assert benchmarking.get_recipe_latest("r2") is None
        assert set(benchmarking.get_latest_by_recipe()) == {"r1"}


# ── compare_runs ─────────────────────────────────────────────────────────────


class TestCompareRuns:
    def test_sets_the_figures_side_by_side_against_the_base(self, store):
        _seed(
            store,
            [
                _record("a", recipe_name="A", results=_chat(40.0)),
                _record("b", recipe_name="B", results=_chat(50.0)),
            ],
        )

        result = benchmarking.compare_runs(["a", "b"])

        assert result["run_ids"] == ["a", "b"]
        assert result["base"] == "a"
        assert result["kind"] == "chat"
        assert {r["view"]["state"] for r in result["runs"].values()} == {"measured"}
        (speed,) = [
            f
            for g in result["groups"]
            for f in g["figures"]
            if f["key"] == "single_user_tps"
        ]
        assert speed["values"]["a"] == {"value": 40.0, "percent": None, "verdict": None}
        # b is 25% more tokens a second than the base: more is better.
        assert speed["values"]["b"] == {
            "value": 50.0,
            "percent": 25.0,
            "verdict": "better",
        }

    def test_another_base_turns_the_same_figures_round(self, store):
        _seed(
            store,
            [
                _record("a", results=_chat(40.0)),
                _record("b", results=_chat(50.0)),
            ],
        )

        result = benchmarking.compare_runs(["a", "b"], base_id="b")

        assert result["base"] == "b"
        speed = next(
            f
            for g in result["groups"]
            for f in g["figures"]
            if f["key"] == "single_user_tps"
        )
        assert speed["values"]["a"]["percent"] == -20.0
        assert speed["values"]["a"]["verdict"] == "worse"

    def test_runs_that_measured_nothing_are_refused_in_words(self, store):
        empty = {"tests": [{"concurrency": 1, "tg_tps": None}]}
        _seed(store, [_record("a"), _record("b", results=empty)])

        with pytest.raises(ValueError, match="b measured nothing"):
            benchmarking.compare_runs(["a", "b"])

    def test_runs_of_different_kinds_are_refused(self, store):
        _seed(
            store,
            [
                _record("a"),
                _record("b", results={"kind": "image", "seconds_per_item": 2.0}),
            ],
        )

        with pytest.raises(ValueError, match="different kinds"):
            benchmarking.compare_runs(["a", "b"])

    def test_returns_none_for_missing_or_resultless_or_too_few_runs(self, store):
        _seed(
            store,
            [
                _record("a"),
                _record("pending", status="running", results=None),
            ],
        )

        assert benchmarking.compare_runs(["a", "missing"]) is None
        assert benchmarking.compare_runs(["a"]) is None
        assert benchmarking.compare_runs(["a", "a"]) is None


# ── persistence primitives ───────────────────────────────────────────────────


class TestPersistence:
    def test_a_created_benchmark_is_readable_again(self, store):
        """Was: the temp file was renamed and left none behind.

        Storage is the database now, so the property worth pinning is the one
        the file mechanics existed to provide — a create is durable and reads
        back — rather than how it reached the disk.
        """
        created = benchmarking.create_benchmark("dep-1")

        stored = _on_disk(store)
        assert isinstance(stored, list)
        assert [b["benchmark_id"] for b in stored] == [created["benchmark_id"]]

    def test_a_failed_write_leaves_the_previous_contents_intact(self, store):
        _seed(store, [_record("keep")])

        with pytest.raises(RuntimeError):
            with benchmarking._atomic_benchmarks() as data:
                data.append(_record("never-saved"))
                raise RuntimeError("boom")

        assert [b["benchmark_id"] for b in _on_disk(store)] == ["keep"]

    def test_reset_cache_forces_a_reload_from_the_store(self, store):
        _seed(store, [_record("first")])
        assert benchmarking.get_benchmark("first") is not None

        benchmarking._save([_record("second")])
        assert benchmarking.get_benchmark("second") is None  # still cached

        benchmarking._reset_cache()
        assert benchmarking.get_benchmark("second") is not None


# ── Per-row writes ───────────────────────────────────────────────────────────


class TestPerRowWrites:
    """One benchmark changing must cost one row, not the whole history."""

    def test_creating_a_benchmark_writes_only_its_own_row(self, store):
        _seed(store, [_record("a"), _record("b"), _record("c")])

        with _rows_written() as statements:
            benchmarking.create_benchmark("dep-1")

        assert len(statements) == 1

    def test_finishing_a_benchmark_writes_only_its_own_row(self, store, benchy_run):
        benchy_run()
        _seed(store, [_record("a"), _record("b")])
        record = benchmarking.create_benchmark("dep-1")

        with _rows_written() as statements:
            benchmarking.execute_benchmark(record["benchmark_id"])

        # Its own row, twice: once as the run starts (so it says it is alive),
        # once as it finishes. Never the other benchmarks.
        assert len(statements) == 2

    def test_the_whole_set_save_writes_only_the_records_that_changed(self, store):
        """The kept API, no longer paying for the rows it was handed unchanged."""
        _seed(store, [_record("a"), _record("b"), _record("c")])

        with _rows_written() as statements:
            benchmarking._save(
                [
                    _record("a"),
                    _record("b", status="error", results={"error": "boom"}),
                    _record("c"),
                ]
            )

        assert len(statements) == 1
        assert benchmarking._get_row("b")["status"] == "error"

    def test_the_whole_set_save_still_removes_records_absent_from_the_set(self, store):
        """The one thing a per-row write must not quietly take away."""
        _seed(store, [_record("gone"), _record("kept")])

        benchmarking._save([_record("kept")])

        assert [b["benchmark_id"] for b in _on_disk(store)] == ["kept"]

    def test_a_record_with_no_id_is_refused_rather_than_written_nowhere(self, store):
        """The whole-set save skips these as noise; one on its own is a caller bug."""
        with pytest.raises(ValueError):
            benchmarking._upsert_row({"deployment_id": "dep-1"})

    def test_a_create_waits_for_a_whole_set_save_already_in_flight(self, store):
        """The lost update the whole-set path was serialised to prevent.

        A whole-set save deletes every row absent from the list it loaded, so a
        create that landed while one was in flight would be deleted by it. The
        per-row write takes the same mutex, so it waits instead.
        """
        _seed(store, [_record("existing")])
        holding = threading.Event()
        release = threading.Event()
        created: list[dict] = []

        def whole_set_save():
            with benchmarking._atomic_benchmarks() as data:
                holding.set()
                release.wait(5)
                data.append(_record("from-the-whole-set"))

        def create():
            created.append(benchmarking.create_benchmark("dep-1"))

        writer = threading.Thread(target=whole_set_save)
        writer.start()
        assert holding.wait(5)
        creator = threading.Thread(target=create)
        creator.start()
        creator.join(0.3)
        assert creator.is_alive(), "the create did not wait for the mutex"

        release.set()
        writer.join(5)
        creator.join(5)

        assert {b["benchmark_id"] for b in _on_disk(store)} == {
            "existing",
            "from-the-whole-set",
            created[0]["benchmark_id"],
        }


# ── delete_benchmark ─────────────────────────────────────────────────────────


class TestDeleteBenchmark:
    """A delete has to hold against the cache, not only against the table."""

    def test_the_row_goes(self, store):
        _seed(store, [_record("keep"), _record("drop")])

        assert benchmarking.delete_benchmark("drop") is True

        assert [b["benchmark_id"] for b in _on_disk(store)] == ["keep"]

    def test_deleting_what_is_not_there_says_so(self, store):
        _seed(store, [_record("keep")])

        assert benchmarking.delete_benchmark("never-existed") is False

        assert [b["benchmark_id"] for b in _on_disk(store)] == ["keep"]

    def test_a_deleted_benchmark_is_gone_from_a_warm_cache(self, store):
        """The bug this exists for: every read path answers from
        ``_bench_cache``, so a delete that only took the row would leave the
        record being listed and fetched until something else marked the cache
        dirty — a delete that undoes itself in front of the operator."""
        _seed(store, [_record("keep"), _record("drop")])
        # Warm every cache-backed read path before the delete.
        assert {b["benchmark_id"] for b in benchmarking.list_benchmarks()} == {
            "keep",
            "drop",
        }
        assert benchmarking.get_benchmark("drop") is not None

        assert benchmarking.delete_benchmark("drop") is True

        assert benchmarking.get_benchmark("drop") is None
        assert [b["benchmark_id"] for b in benchmarking.list_benchmarks()] == ["keep"]
        assert benchmarking.get_benchmarks_for_recipe("qwen3-30b") == [
            b for b in benchmarking.list_benchmarks() if b["benchmark_id"] == "keep"
        ]

    def test_it_takes_one_row_rather_than_rewriting_the_history(self, store):
        """The same property the per-row writes have: one DELETE, no reload of
        the table to learn that one record is gone."""
        _seed(store, [_record(f"b{i}") for i in range(6)])
        benchmarking.list_benchmarks()  # warm the cache

        with _rows_written() as statements:
            benchmarking.delete_benchmark("b3")

        assert len(statements) == 1
        assert statements[0].strip().upper().startswith("DELETE")

    def test_the_cache_still_answers_for_everything_else(self, store):
        """Evicting one entry, not resetting the cache: the remaining records
        stay loaded, so the next read does not go back to the database."""
        _seed(store, [_record("keep"), _record("drop")])
        benchmarking.list_benchmarks()

        benchmarking.delete_benchmark("drop")

        with _rows_written() as statements:
            assert benchmarking.get_benchmark("keep") is not None
        assert statements == []


# ── Retention ────────────────────────────────────────────────────────────────


class TestRetention:
    def test_expired_records_are_deleted_from_the_store_not_merely_hidden(self, store):
        """The purge used to filter the answer and leave the rows.

        It logged "Purged N expired benchmark records" every time it ran, on a
        store that never lost one — so retention was a claim in the log and the
        table grew without bound.
        """
        _seed(
            store,
            [
                _record("fresh", started_at=YESTERDAY),
                _record("stale", started_at=EXPIRED),
            ],
        )

        benchmarking.list_benchmarks()

        assert [b["benchmark_id"] for b in _on_disk(store)] == ["fresh"]

    def test_purging_the_last_record_does_not_re_import_the_json_file(self, store):
        """The import is keyed on the ``meta`` table, never on an empty table.

        Emptying the store by retention is exactly the state a "is the table
        empty" check would mistake for a fresh install — and it would import
        the ninety-day-old records straight back.
        """
        store.write_text(json.dumps([_record("stale", started_at=EXPIRED)]))
        benchmarking._reset_cache()

        assert benchmarking.list_benchmarks() == []
        assert benchmarking.list_benchmarks() == []
        assert _on_disk(store) == []

    def test_a_point_read_triggers_the_one_time_json_import(self, store, benchy_run):
        """``execute_benchmark`` reads one row now, so the import must happen there."""
        store.write_text(
            json.dumps(
                [
                    _record(
                        "from-json",
                        status="running",
                        completed_at=None,
                        results=None,
                        params={"port": 8000},
                    )
                ]
            )
        )
        benchmarking._reset_cache()
        benchy_run()

        benchmarking.execute_benchmark("from-json")

        assert benchmarking.get_benchmark("from-json")["status"] == "completed"


# ── A run does not hold the store ────────────────────────────────────────────


class TestARunDoesNotHoldTheStore:
    """A benchmark takes minutes; nothing else may wait for it."""

    @staticmethod
    def _slow_driver(monkeypatch):
        started, release = threading.Event(), threading.Event()

        def driver(record, params):
            started.set()
            assert release.wait(30)
            return {"throughput": 1.0}

        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
        monkeypatch.setitem(benchmarking.DRIVERS, "chat", driver)
        return started, release

    def test_reads_and_writes_go_through_while_one_runs(self, store, monkeypatch):
        started, release = self._slow_driver(monkeypatch)
        _seed(store, [_record("old")])
        running = benchmarking.create_benchmark("dep-1")
        worker = threading.Thread(
            target=benchmarking.execute_benchmark, args=(running["benchmark_id"],)
        )
        worker.start()
        try:
            assert started.wait(10)
            # The lock's own timeout here is 5 s: held for the run, each of
            # these would raise filelock.Timeout.
            other = benchmarking.create_benchmark("dep-2")
            assert benchmarking.delete_benchmark("old") is True
            listed = {b["benchmark_id"] for b in benchmarking.list_benchmarks()}
            assert listed == {running["benchmark_id"], other["benchmark_id"]}
        finally:
            release.set()
            worker.join(10)
        done = benchmarking.get_benchmark(running["benchmark_id"])
        assert done["status"] == "completed"
        assert "heartbeat_at" not in done
        # The write-back did not undo what happened meanwhile.
        assert benchmarking.get_benchmark("old") is None
        assert benchmarking.get_benchmark(other["benchmark_id"]) is not None

    def test_a_benchmark_removed_while_it_ran_is_not_brought_back(
        self, store, monkeypatch
    ):
        started, release = self._slow_driver(monkeypatch)
        running = benchmarking.create_benchmark("dep-1")
        worker = threading.Thread(
            target=benchmarking.execute_benchmark, args=(running["benchmark_id"],)
        )
        worker.start()
        assert started.wait(10)
        benchmarking.delete_benchmark(running["benchmark_id"])
        release.set()
        worker.join(10)
        assert benchmarking.get_benchmark(running["benchmark_id"]) is None
        assert _on_disk(store) == []


class TestOneBenchmarkPerRun:
    """Two benchmarks on one run measure each other, so the second is refused."""

    def test_a_second_on_the_same_run_is_refused(self, store):
        first = benchmarking.create_benchmark("dep-1")
        with pytest.raises(benchmarking.BenchmarkBusy) as raised:
            benchmarking.create_benchmark("dep-1")
        assert first["benchmark_id"] in str(raised.value)
        assert len(_on_disk(store)) == 1

    def test_another_run_or_a_finished_benchmark_does_not_block(self, store):
        first = benchmarking.create_benchmark("dep-1")
        benchmarking.create_benchmark("dep-2")
        first["status"] = "completed"
        benchmarking._upsert_row(first)
        benchmarking.create_benchmark("dep-1")

    def test_a_benchmark_nothing_runs_any_more_does_not_block(self, store):
        old = _record("stale", deployment_id="dep-1", status="running")
        old["started_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        _seed(store, [old])
        benchmarking.create_benchmark("dep-1")


class TestCompareRefusals:
    def test_one_still_measuring_is_refused_in_words_not_missing(self, store):
        _seed(
            store,
            [_record("a"), _record("pending", status="running", results=None)],
        )

        with pytest.raises(ValueError, match="still measuring"):
            benchmarking.compare_runs(["a", "pending"])

    def test_a_failed_one_and_an_unknown_base_are_refused(self, store):
        _seed(
            store,
            [
                _record("a"),
                _record("b"),
                _record("bad", status="error", results={"error": "HTTP 400"}),
            ],
        )

        with pytest.raises(ValueError, match="failed"):
            benchmarking.compare_runs(["a", "bad"])
        with pytest.raises(ValueError, match="base_id"):
            benchmarking.compare_runs(["a", "b"], "zzz")


class TestInterruptedBenchmarks:
    """A restart leaves `running` records that nothing finishes."""

    def _aged(self, benchmark_id, *, seconds, key="started_at", **extra):
        rec = _record(benchmark_id, status="running", **extra)
        rec[key] = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        return rec

    def test_a_silent_one_fails_with_a_reason_and_can_then_be_deleted(self, store):
        _seed(store, [self._aged("gone", seconds=3600)])

        assert benchmarking.sweep_interrupted() == 1

        record = benchmarking.get_benchmark("gone")
        assert record["status"] == "error"
        assert "interrupted" in record["results"]["error"]
        assert record["completed_at"]
        assert benchmarking.delete_benchmark("gone") is True

    def test_one_another_process_is_still_running_is_left_alone(self, store):
        # Started long ago, but its process is still saying so.
        alive = self._aged("alive", seconds=3600)
        alive["heartbeat_at"] = datetime.now(timezone.utc).isoformat()
        fresh = self._aged("fresh", seconds=5)
        _seed(store, [alive, fresh])

        assert benchmarking.sweep_interrupted() == 0
        assert benchmarking.get_benchmark("alive")["status"] == "running"
        assert benchmarking.get_benchmark("fresh")["status"] == "running"

    def test_a_finished_benchmark_is_not_touched(self, store):
        done = _record("done", status="completed")
        done["started_at"] = "2020-01-01T00:00:00+00:00"
        _seed(store, [done])
        assert benchmarking.sweep_interrupted() == 0
        assert benchmarking.get_benchmark("done")["status"] == "completed"

    def test_the_sweeper_is_a_registered_leader_loop(self):
        from spark_pulse import app
        from spark_pulse.tools import leadership

        app._register_leader_loops()
        assert "benchmark-sweeper" in leadership.registered_loop_names()


def test_simulation_keeps_its_benchmarks_out_of_the_repository():
    """The simulated store is a file git ignores, not a tracked one."""
    import subprocess
    import sys
    from pathlib import Path

    code = "from spark_pulse.mock import benchmarking as b; print(b._BENCHMARKS_PATH)"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    path = Path(out.stdout.strip().splitlines()[-1])
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", str(path)],
        cwd=path.parent,
        capture_output=True,
    )
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", str(path)], cwd=path.parent, capture_output=True
    )
    assert tracked.returncode != 0, f"{path} is tracked"
    assert ignored.returncode == 0, f"{path} is not gitignored"


class TestCancelling:
    def test_a_cancel_request_ends_the_tool_that_is_running(self, monkeypatch):
        import sys
        import time

        monkeypatch.setattr(benchmarking, "CANCEL_POLL_SECONDS", 0.1)
        asked = {"n": 0}

        def requested(benchmark_id):
            asked["n"] += 1
            return asked["n"] > 2

        monkeypatch.setattr(benchmarking, "_cancel_requested", requested)
        started = time.monotonic()
        with pytest.raises(benchmarking.BenchmarkCancelled):
            benchmarking._run_tool(
                [sys.executable, "-c", "import time; time.sleep(60)"], 120, "b1"
            )
        assert time.monotonic() - started < 10

    def test_a_tool_that_runs_too_long_is_killed(self, monkeypatch):
        import subprocess
        import sys

        monkeypatch.setattr(benchmarking, "CANCEL_POLL_SECONDS", 0.1)
        monkeypatch.setattr(benchmarking, "_cancel_requested", lambda i: False)
        with pytest.raises(subprocess.TimeoutExpired):
            benchmarking._run_tool(
                [sys.executable, "-c", "import time; time.sleep(60)"], 0, "b1"
            )

    def test_a_finished_tool_returns_what_it_said(self, monkeypatch):
        import sys

        done = benchmarking._run_tool(
            [sys.executable, "-c", "print('hello')"], 60, "b1"
        )
        assert done.returncode == 0 and done.stdout.strip() == "hello"

    def test_the_request_is_a_field_of_the_stored_record(self, store):
        record = benchmarking.create_benchmark("dep-1", params={})
        assert benchmarking._cancel_requested(record["benchmark_id"]) is False
        assert benchmarking.cancel_benchmark(record["benchmark_id"]) is True
        assert benchmarking._cancel_requested(record["benchmark_id"]) is True
        assert benchmarking.cancel_benchmark("nope") is False
