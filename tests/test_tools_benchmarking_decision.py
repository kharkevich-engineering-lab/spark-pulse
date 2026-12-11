"""The decision benchmark of the REAL ``benchmarking`` module.

A decision run (a System 1 model) is asked typed questions about a state over a
Jev-shaped ``POST /v1/systemone`` and answers with probabilities. The engine here
is an ``httpx.MockTransport`` answering in the shapes Clef-Flash and Laya
answered on a GB10 in December 2026.
"""

from __future__ import annotations

import importlib
import json

import httpx
import pytest
from filelock import FileLock

import spark_pulse.tools as tools_pkg

_SIM_BENCHMARKING = tools_pkg.benchmarking
benchmarking = importlib.import_module("spark_pulse.tools.benchmarking")
tools_pkg.benchmarking = _SIM_BENCHMARKING


@pytest.fixture(autouse=True)
def _keep_simulation_binding(monkeypatch):
    monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
    # The fake answers at once; ten seconds of batches would be thousands.
    monkeypatch.setitem(benchmarking.DECISION_DEFAULTS, "min_seconds", 0)
    yield
    tools_pkg.benchmarking = _SIM_BENCHMARKING


@pytest.fixture()
def store(tmp_path, monkeypatch):
    path = tmp_path / "benchmarks.json"
    monkeypatch.setattr(benchmarking, "_BENCHMARKS_PATH", path)
    monkeypatch.setattr(
        benchmarking, "_BENCHMARKS_LOCK", FileLock(f"{path}.lock", timeout=5)
    )
    benchmarking._reset_cache()
    yield path
    benchmarking._reset_cache()


GOLD = {(r["state"], r["instructions"]): r for r in benchmarking.bench_decisions()}


class _Engine:
    """Answers every question: ``right`` of the time on the gold option with
    ``confidence``, otherwise on another option. Statements come back as a bare
    number, scores keyed by level name, as Laya and Clef do."""

    def __init__(self, *, confidence=0.9, wrong_every=0, status=200, missing=False):
        self.confidence = confidence
        self.wrong_every = wrong_every
        self.status = status
        self.missing = missing
        self.asked = 0
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "listed/model"}]})
        if request.url.path != "/v1/systemone":
            return httpx.Response(404, text="no such route")
        if self.status != 200:
            return httpx.Response(self.status, text="model is loading")
        body = json.loads(request.content)
        answers = {}
        for qid, q in body["questions"].items():
            self.asked += 1
            row = GOLD.get((body["state"], q["instructions"]))
            wrong = bool(self.wrong_every) and self.asked % self.wrong_every == 0
            answers[qid] = self._answer(q, row, wrong)
        if self.missing:
            answers.popitem()
        return httpx.Response(200, json={"answers": answers})

    def _answer(self, q, row, wrong):
        c = self.confidence
        if q["type"] == "noul":
            truth = (row or {}).get("gold", "true") == "true"
            return c if truth != wrong else 1 - c
        keys = list(q["criteria"]) if q["type"] == "choice" else list(q["criteria"])
        gold = (row or {}).get("gold", "0")
        if q["type"] == "score":
            gold = q["criteria"][int(gold)]
        pick = gold if not wrong else next(k for k in keys if k != gold)
        rest = (1 - c) / (len(keys) - 1)
        return {"probabilities": {k: (c if k == pick else rest) for k in keys}}

    def sent(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


@pytest.fixture()
def engine(monkeypatch):
    real_client = httpx.Client

    def install(**kwargs) -> _Engine:
        fake = _Engine(**kwargs)
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda *a, **k: real_client(transport=httpx.MockTransport(fake)),
        )
        return fake

    return install


def _bench(monkeypatch, params=None):
    record = {
        "id": "dep-1",
        "port": 30000,
        "model": "Cloudflare/clef-flash",
        "served_model": "Cloudflare/clef-flash",
        "serves": "decision",
    }
    monkeypatch.setattr(tools_pkg.deploy_dispatch, "get_deployment", lambda _id: record)
    created = benchmarking.create_benchmark("dep-1", params=params or {})
    benchmarking.execute_benchmark(created["benchmark_id"])
    return benchmarking.get_benchmark(created["benchmark_id"])


class TestQuestions:
    def test_the_packaged_set_is_balanced_and_labelled(self):
        rows = benchmarking.bench_decisions()
        assert len(rows) == 160
        assert {r["lang"] for r in rows} == {"en", "ru"}
        scored = [r for r in rows if r["split"] == "test"]
        assert len(scored) == 120
        assert {
            k: sum(r["type"] == k for r in scored) for k in ("choice", "noul", "score")
        } == {
            "choice": 40,
            "noul": 40,
            "score": 40,
        }
        for r in rows:
            if r["type"] == "choice":
                assert r["gold"] in r["criteria"]
            elif r["type"] == "score":
                assert 0 <= int(r["gold"]) < len(r["criteria"])
            else:
                # Written as statements: Laya reads a question as "no".
                assert r["gold"] in ("true", "false")
                assert not r["instructions"].rstrip().endswith("?")

    def test_a_language_picks_its_own_rows(self):
        assert {r["lang"] for r in benchmarking.bench_decisions("ru")} == {"ru"}
        assert len(benchmarking.bench_decisions("en")) == 80


class TestProbabilities:
    def test_a_statement_answered_as_a_number_or_an_object(self):
        row = {"id": "x", "type": "noul", "criteria": None}
        assert benchmarking.decision_probabilities(row, 0.8) == {
            "true": 0.8,
            "false": pytest.approx(0.2),
        }
        assert (
            benchmarking.decision_probabilities(row, {"probability": 0.25})["true"]
            == 0.25
        )
        assert (
            benchmarking.decision_probabilities(row, {"probabilities": {"true": 0.6}})[
                "true"
            ]
            == 0.6
        )

    def test_a_score_keyed_by_level_name_or_index(self):
        row = {"id": "x", "type": "score", "criteria": ["low", "mid", "high"]}
        by_name = benchmarking.decision_probabilities(
            row, {"probabilities": {"low": 0.1, "mid": 0.1, "high": 0.8}}
        )
        by_index = benchmarking.decision_probabilities(
            row, {"probabilities": {"0": 0.1, "1": 0.1, "2": 0.8}}
        )
        assert by_name == by_index == {"0": 0.1, "1": 0.1, "2": 0.8}

    def test_an_answer_with_no_probability_fails_loudly(self):
        with pytest.raises(RuntimeError, match="no probability"):
            benchmarking.decision_probabilities(
                {"id": "x", "type": "noul"}, {"label": "yes"}
            )


class TestScores:
    def test_a_sure_right_answer_scores_perfectly(self):
        rows = [{"probs": {"a": 1.0, "b": 0.0}, "gold": "a"}] * 4
        assert benchmarking.decision_scores(rows) == {
            "accuracy": 1.0,
            "brier": 0.0,
            "ece": 0.0,
        }

    def test_an_overconfident_model_is_cooled_by_its_temperature(self):
        """Right half the time at 0.99: a temperature above one brings the
        probabilities down towards what the answers deserve."""
        rows = [
            {"probs": {"a": 0.99, "b": 0.01}, "gold": "a"},
            {"probs": {"a": 0.99, "b": 0.01}, "gold": "b"},
        ] * 5
        assert benchmarking.fit_temperature(rows) > 3
        assert benchmarking.decision_scores(rows)["ece"] == pytest.approx(0.49)


class TestDecision:
    def test_every_question_is_scored_and_batches_are_timed(
        self, store, engine, monkeypatch
    ):
        fake = engine(wrong_every=10)
        b = _bench(monkeypatch, {"latency_requests": 3, "warmup": False})
        assert b["status"] == "completed", b.get("error")
        r = b["results"]
        assert r["kind"] == "decision"
        assert r["api"] == "systemone"
        assert r["questions_scored"] == 120 and r["questions_dev"] == 40
        assert 0.85 <= r["accuracy"] <= 0.95
        for key in (
            "accuracy_choice",
            "accuracy_noul",
            "accuracy_score",
            "brier",
            "brier_calibrated",
            "ece",
            "ece_calibrated",
        ):
            assert isinstance(r[key], float), key
        assert set(r["temperatures"]) == {"choice", "noul", "score"}
        assert r["batch_size"] == 10
        assert r["settings"]["latency_requests"] == 3
        assert r["question_seconds_p50"] <= r["question_seconds_p95"]
        assert r["gpu_energy_item"] == "question"
        assert r["items"] == 160
        bodies = [json.loads(q.content) for q in fake.sent("/v1/systemone")]
        assert len(bodies) == 160 + 3
        assert all(b["model"] == "Cloudflare/clef-flash" for b in bodies)
        assert [len(b["questions"]) for b in bodies[-3:]] == [10, 10, 10]

    def test_a_language_and_a_batch_size_are_honoured(self, store, engine, monkeypatch):
        fake = engine()
        r = _bench(
            monkeypatch,
            {"language": "ru", "batch_size": 4, "latency_requests": 1, "warmup": False},
        )["results"]
        assert r["questions_scored"] + r["questions_dev"] == 80
        assert r["settings"]["language"] == "ru"
        assert len(json.loads(fake.sent("/v1/systemone")[-1].content)["questions"]) == 4

    def test_an_unknown_language_is_refused_in_words(self, store, engine, monkeypatch):
        engine()
        b = _bench(monkeypatch, {"language": "de"})
        assert b["status"] == "error"
        assert "language must be one of all, en, ru" in b["results"]["error"]

    def test_a_refusal_fails_the_benchmark_with_the_engines_words(
        self, store, engine, monkeypatch
    ):
        engine(status=503)
        b = _bench(monkeypatch, {"warmup": False})
        assert b["status"] == "error"
        assert "503 model is loading" in b["results"]["error"]

    def test_an_answer_missing_a_question_fails(self, store, engine, monkeypatch):
        engine(missing=True)
        b = _bench(monkeypatch, {"warmup": False})
        assert b["status"] == "error"
        assert "answered" in b["results"]["error"]

    def test_the_kind_has_a_driver(self):
        assert benchmarking.benchmark_kind("decision") == "decision"
