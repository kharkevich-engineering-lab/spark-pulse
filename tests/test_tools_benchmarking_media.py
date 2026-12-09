"""The picture and clip benchmark of the REAL ``spark_pulse.tools.benchmarking``.

A run that serves pictures or clips is timed over its own HTTP API rather than
by llama-benchy. The engine here is an ``httpx.MockTransport`` that answers the
shapes both image engines were read to have: JSON for a picture, a multipart
form and a polled job for a clip.

The real submodule is imported the way ``test_tools_benchmarking_real.py``
does it, and the simulation binding is put back for every other test module.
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
def _keep_simulation_binding():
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


class _Engine:
    """A stand-in engine: records every request and answers as told."""

    def __init__(
        self, *, polls_before_done=1, final="completed", picture_status=200, usage=True
    ):
        self.usage = usage
        self.requests: list[httpx.Request] = []
        self.polls_before_done = polls_before_done
        self.final = final
        self.picture_status = picture_status
        self._polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "listed/model"}]})
        if path == "/v1/images/generations":
            if self.picture_status != 200:
                return httpx.Response(self.picture_status, text="size not supported")
            return httpx.Response(200, json={"data": [{"b64_json": "x" * 400}]})
        if path == "/v1/videos" and request.method == "POST":
            return httpx.Response(200, json={"id": "job-1", "status": "queued"})
        if path == "/v1/videos/job-1":
            self._polls += 1
            if self._polls <= self.polls_before_done:
                return httpx.Response(200, json={"status": "in_progress"})
            body = {"status": self.final}
            if self.final != "completed":
                body["error"] = {"message": "out of memory"}
            return httpx.Response(200, json=body)
        if path == "/v1/videos/job-1/content":
            return httpx.Response(200, content=b"m" * 1234)
        if path == "/v1/embeddings":
            if self.picture_status != 200:
                return httpx.Response(self.picture_status, text="input too long")
            texts = json.loads(request.content)["input"]
            answer: dict = {"data": [{"embedding": [0.0] * 8} for _ in texts]}
            if self.usage:
                answer["usage"] = {"prompt_tokens": 10 * len(texts)}
            return httpx.Response(200, json=answer)
        return httpx.Response(404, text="no such route")

    def sent(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


@pytest.fixture()
def engine(monkeypatch):
    """Route the driver's ``httpx.Client`` to a stand-in engine; no sleeping."""
    real_client = httpx.Client

    def install(**kwargs) -> _Engine:
        fake = _Engine(**kwargs)
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda *a, **k: real_client(transport=httpx.MockTransport(fake)),
        )
        return fake

    monkeypatch.setattr(benchmarking.time, "sleep", lambda _s: None)
    return install


def _run_of(monkeypatch, **fields):
    record = {"id": "dep-1", "port": 8000, "model": "org/repo", **fields}
    monkeypatch.setattr(tools_pkg.deploy_dispatch, "get_deployment", lambda _id: record)


def _finished(benchmark_id: str) -> dict:
    return benchmarking.get_benchmark(benchmark_id)


class TestWhichDriver:
    @pytest.mark.parametrize(
        ("serves", "kind"),
        [
            (None, "chat"),
            ("chat", "chat"),
            ("image", "image"),
            ("video", "video"),
            ("embedding", "embedding"),
            ("speech", None),
        ],
    )
    def test_a_kind_is_measured_by_its_driver_or_by_none(self, serves, kind):
        assert benchmarking.benchmark_kind(serves) == kind

    def test_a_kind_with_no_driver_is_told_so_by_name(self):
        reason = benchmarking.no_driver_reason("speech")
        assert "no benchmark driver exists for speech yet" in reason
        # The kinds that can be measured are read off the table, not typed in.
        assert reason.endswith("chat, embedding, image, video")

    def test_a_run_of_such_a_kind_fails_with_the_same_words(self, store, monkeypatch):
        """The router refuses first; a record made some other way says why."""
        _run_of(monkeypatch, serves="speech")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "no benchmark driver exists for speech" in done["results"]["error"]

    def test_a_new_kind_is_one_function_and_one_row(self, store, monkeypatch):
        monkeypatch.setitem(
            benchmarking.DRIVERS, "speech", lambda record, params: {"kind": "speech"}
        )
        assert benchmarking.benchmark_kind("speech") == "speech"
        _run_of(monkeypatch, serves="speech")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        assert _finished(record["benchmark_id"])["results"] == {"kind": "speech"}


class TestEmbeddings:
    def test_batches_are_timed_after_one_that_is_thrown_away(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 3, "batch_size": 4, "words": 12}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "completed", done["results"]
        results = done["results"]
        sent = fake.sent("/v1/embeddings")
        assert len(sent) == 4  # the warm-up and three measured
        bodies = [json.loads(r.content) for r in sent]
        assert all(b["model"] == "org/embed" and len(b["input"]) == 4 for b in bodies)
        texts = [text for b in bodies for text in b["input"]]
        assert all(len(text.split()) == 12 for text in texts)
        # No text repeats, so nothing is answered from a cache.
        assert len(set(texts)) == len(texts)
        assert results["kind"] == "embedding" and results["tool"] == "spark-pulse"
        assert results["requests"] == 3 and results["texts"] == 12
        assert results["tokens"] == 120 and results["dimensions"] == 8
        assert results["settings"] == {"batch_size": 4, "words": 12}
        assert results["warmup_seconds"] is not None
        assert results["seconds_min"] <= results["seconds_per_request"]
        assert results["seconds_per_request"] <= results["seconds_max"]
        for key in ("requests_per_second", "texts_per_second", "tokens_per_second"):
            assert key in results
        assert results["tests"][0].keys() == {"seconds", "tokens"}
        # Generated tokens are not what was measured.
        assert "throughput" not in results and "seconds_per_item" not in results

    def test_the_defaults_are_twenty_requests_of_sixteen_texts(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        results = _finished(record["benchmark_id"])["results"]
        assert len(fake.sent("/v1/embeddings")) == 21
        assert results["settings"] == {"batch_size": 16, "words": 128}

    def test_tokens_a_second_is_not_guessed_when_the_server_counts_none(
        self, store, engine, monkeypatch
    ):
        engine(usage=False)
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 2, "warmup": False}
        )
        benchmarking.execute_benchmark(record["benchmark_id"])
        results = _finished(record["benchmark_id"])["results"]
        assert results["tokens"] is None and results["tokens_per_second"] is None
        assert results["warmup_seconds"] is None and results["requests"] == 2

    def test_refused_texts_are_an_error_with_the_engines_words(
        self, store, engine, monkeypatch
    ):
        engine(picture_status=400)
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "refused the texts: 400 input too long" in done["results"]["error"]


class TestPictures:
    def test_three_pictures_are_timed_after_one_that_is_thrown_away(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="image", served_model="org/repo")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "completed"
        results = done["results"]
        # One warm-up and three measured: the first request after a start pays
        # for what the engine loads lazily, and is not what a picture costs.
        assert len(fake.sent("/v1/images/generations")) == 4
        assert results["items"] == 3 and len(results["tests"]) == 3
        assert results["warmup_seconds"] is not None
        assert results["kind"] == "image" and results["tool"] == "spark-pulse"
        assert results["seconds_min"] <= results["seconds_per_item"]
        assert results["seconds_per_item"] <= results["seconds_max"]
        assert results["settings"] == {"size": "1024x1024"}
        # Tokens are not what was measured, so the token figures are absent
        # rather than filled with something else.
        assert "throughput" not in results and "ttft_ms" not in results

    def test_the_request_is_the_images_api_with_what_was_asked(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="image", served_model="served-name")
        record = benchmarking.create_benchmark(
            "dep-1",
            params={
                "requests": 1,
                "warmup": False,
                "size": "512x512",
                "steps": 4,
                "guidance_scale": 3.5,
            },
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        (request,) = fake.sent("/v1/images/generations")
        body = json.loads(request.content)
        assert body["model"] == "served-name"
        assert body["size"] == "512x512"
        assert body["num_inference_steps"] == 4
        assert body["guidance_scale"] == 3.5
        assert body["response_format"] == "b64_json"
        results = _finished(record["benchmark_id"])["results"]
        assert results["warmup_seconds"] is None
        assert results["settings"] == {
            "size": "512x512",
            "steps": 4,
            "guidance_scale": 3.5,
        }

    def test_steps_are_left_to_the_server_unless_asked_for(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="image", served_model="m")
        record = benchmarking.create_benchmark("dep-1", params={"requests": 1})

        benchmarking.execute_benchmark(record["benchmark_id"])

        body = json.loads(fake.sent("/v1/images/generations")[0].content)
        assert "num_inference_steps" not in body

    def test_a_run_with_no_served_name_is_asked_what_it_answers_to(
        self, store, engine, monkeypatch
    ):
        """An image run's record carried an empty ``served_model`` on the
        cluster; the server's own listing is the name it takes."""
        fake = engine()
        _run_of(monkeypatch, serves="image", served_model="")
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 1, "warmup": False}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        body = json.loads(fake.sent("/v1/images/generations")[0].content)
        assert body["model"] == "listed/model"
        assert _finished(record["benchmark_id"])["results"]["model"] == "listed/model"

    def test_a_run_on_a_peer_is_asked_at_the_peers_address(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(
            monkeypatch,
            serves="image",
            served_model="m",
            port=8001,
            nodes=["10.0.0.11"],
            ranks=[{"rank": 0, "node": "10.0.0.11", "is_head": True}],
        )
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 1, "warmup": False}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        request = fake.sent("/v1/images/generations")[0]
        assert (request.url.host, request.url.port) == ("10.0.0.11", 8001)

    def test_a_refused_picture_is_an_error_with_the_engines_words(
        self, store, engine, monkeypatch
    ):
        engine(picture_status=400)
        _run_of(monkeypatch, serves="image", served_model="m")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "400" in done["results"]["error"]
        assert "size not supported" in done["results"]["error"]

    def test_the_request_count_is_bounded(self, store, engine, monkeypatch):
        fake = engine()
        _run_of(monkeypatch, serves="image", served_model="m")
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 500, "warmup": False}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        assert len(fake.sent("/v1/images/generations")) == 20

    def test_llama_benchy_is_never_started_for_a_picture(
        self, store, engine, monkeypatch
    ):
        engine()
        _run_of(monkeypatch, serves="image", served_model="m")
        monkeypatch.setattr(
            benchmarking.subprocess,
            "run",
            lambda *a, **k: pytest.fail("llama-benchy was started"),
        )
        record = benchmarking.create_benchmark("dep-1", params={"requests": 1})

        benchmarking.execute_benchmark(record["benchmark_id"])

        assert _finished(record["benchmark_id"])["status"] == "completed"


class TestClips:
    def test_one_clip_is_made_polled_and_fetched(self, store, engine, monkeypatch):
        fake = engine(polls_before_done=3)
        _run_of(monkeypatch, serves="video", served_model="org/video")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "completed"
        results = done["results"]
        # One clip and no warm-up by default: a clip takes minutes.
        assert len(fake.sent("/v1/videos")) == 1
        assert len(fake.sent("/v1/videos/job-1")) == 4
        assert len(fake.sent("/v1/videos/job-1/content")) == 1
        assert results["kind"] == "video" and results["items"] == 1
        assert results["warmup_seconds"] is None
        assert results["tests"][0]["bytes"] == 1234
        assert results["settings"] == {"seconds": 3}

    def test_the_job_is_a_multipart_form_with_what_was_asked(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="video", served_model="org/video")
        record = benchmarking.create_benchmark(
            "dep-1", params={"size": "1280x704", "seconds": 5, "steps": 20}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        (request,) = fake.sent("/v1/videos")
        assert request.headers["content-type"].startswith("multipart/form-data")
        body = request.content.decode()
        for name, value in (
            ("model", "org/video"),
            ("size", "1280x704"),
            ("seconds", "5"),
            ("num_inference_steps", "20"),
        ):
            assert f'name="{name}"\r\n\r\n{value}\r\n' in body

    def test_frames_and_a_rate_replace_seconds(self, store, engine, monkeypatch):
        """``seconds`` is 24 frames each on vLLM-Omni whatever the model was
        made for; frames and a rate say the same length on both engines."""
        fake = engine()
        _run_of(monkeypatch, serves="video", served_model="m")
        record = benchmarking.create_benchmark(
            "dep-1", params={"num_frames": 81, "fps": 16}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        body = fake.sent("/v1/videos")[0].content.decode()
        assert 'name="num_frames"\r\n\r\n81\r\n' in body
        assert 'name="fps"\r\n\r\n16\r\n' in body
        assert 'name="seconds"' not in body
        settings = _finished(record["benchmark_id"])["results"]["settings"]
        assert settings == {"num_frames": 81, "fps": 16}

    def test_a_clip_that_fails_is_an_error_with_the_engines_reason(
        self, store, engine, monkeypatch
    ):
        engine(final="failed")
        _run_of(monkeypatch, serves="video", served_model="m")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "failed" in done["results"]["error"]
        assert "out of memory" in done["results"]["error"]

    def test_a_clip_still_being_made_at_the_deadline_is_an_error(
        self, store, engine, monkeypatch
    ):
        engine(polls_before_done=10**6)
        _run_of(monkeypatch, serves="video", served_model="m")
        clock = iter(range(0, 10**6, 100))
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: next(clock))
        record = benchmarking.create_benchmark("dep-1", params={"timeout": 250})

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "still in_progress after 250s" in done["results"]["error"]


class TestBesideChatResults:
    def test_a_comparison_never_sets_seconds_beside_tokens(self, store):
        """Two kinds share no figure, so a comparison of them has none."""
        chat = {"throughput": 40.0, "ttft_ms": 100.0}
        picture = {"kind": "image", "seconds_per_item": 2.1, "items": 3}
        benchmarking._save(
            [
                {
                    "benchmark_id": bid,
                    "deployment_id": "d",
                    "recipe_id": "r",
                    "recipe_name": bid,
                    "status": "completed",
                    "started_at": "2099-01-01T00:00:00+00:00",
                    "completed_at": "2099-01-01T00:01:00+00:00",
                    "params": {},
                    "results": results,
                }
                for bid, results in (("chat", chat), ("picture", picture))
            ]
        )
        benchmarking._reset_cache()

        compared = benchmarking.compare_runs(["chat", "picture"])

        assert compared is not None
        assert compared["comparison"] == {}
