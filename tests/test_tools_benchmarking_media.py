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
import struct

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


@pytest.fixture(autouse=True)
def _no_node_to_ask(monkeypatch, request):
    """No agent here: a reading is nothing unless a test says what it is."""
    if request.cls is None or request.cls.__name__ != "TestReadingTheNode":
        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)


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
        self,
        *,
        polls_before_done=1,
        final="completed",
        picture_status=200,
        usage=True,
        said=None,
        clip=b"m" * 1234,
        job="job-1",
        content_status=200,
        embeddings_short=0,
        down=False,
    ):
        self.clip = clip
        self.job = job
        self.content_status = content_status
        self.embeddings_short = embeddings_short
        self.down = down
        self.usage = usage
        self.said = said or {}
        self.requests: list[httpx.Request] = []
        self.polls_before_done = polls_before_done
        self.final = final
        self.picture_status = picture_status
        self._polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.down and path != "/v1/models":
            raise httpx.ConnectError("connection refused", request=request)
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "listed/model"}]})
        if path == "/v1/images/generations":
            if self.picture_status != 200:
                return httpx.Response(self.picture_status, text="size not supported")
            return httpx.Response(200, json={"data": [{"b64_json": "x" * 400}]})
        if path == "/v1/videos" and request.method == "POST":
            return httpx.Response(200, json={"id": self.job, "status": "queued"})
        if path == "/v1/videos/job-1":
            self._polls += 1
            if self._polls <= self.polls_before_done:
                return httpx.Response(200, json={"status": "in_progress"})
            body = {"status": self.final, **self.said}
            if self.final != "completed":
                body["error"] = {"message": "out of memory"}
            return httpx.Response(200, json=body)
        if path == "/v1/videos/job-1/content":
            if self.content_status != 200:
                return httpx.Response(self.content_status, text="file is gone")
            return httpx.Response(200, content=self.clip)
        if path == "/v1/embeddings":
            if self.picture_status != 200:
                return httpx.Response(self.picture_status, text="input too long")
            texts = json.loads(request.content)["input"]
            answer: dict = {
                "data": [
                    {"embedding": [0.0] * 8}
                    for _ in texts[: len(texts) - self.embeddings_short]
                ]
            }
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
            ("speech", "speech"),
            ("transcription", "transcription"),
            ("music", "music"),
            ("hologram", None),
        ],
    )
    def test_a_kind_is_measured_by_its_driver_or_by_none(self, serves, kind):
        assert benchmarking.benchmark_kind(serves) == kind

    def test_a_kind_with_no_driver_is_told_so_by_name(self):
        reason = benchmarking.no_driver_reason("hologram")
        assert "no benchmark driver exists for hologram yet" in reason
        # The kinds that can be measured are read off the table, not typed in.
        assert reason.endswith(
            "chat, decision, embedding, image, music, speech, transcription, video"
        )

    def test_a_run_of_such_a_kind_fails_with_the_same_words(self, store, monkeypatch):
        """The router refuses first; a record made some other way says why."""
        _run_of(monkeypatch, serves="hologram")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert "no benchmark driver exists for hologram" in done["results"]["error"]

    def test_a_new_kind_is_one_function_and_one_row(self, store, monkeypatch):
        monkeypatch.setitem(
            benchmarking.DRIVERS,
            "hologram",
            lambda record, params: {"kind": "hologram"},
        )
        assert benchmarking.benchmark_kind("hologram") == "hologram"
        _run_of(monkeypatch, serves="hologram")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        assert _finished(record["benchmark_id"])["results"]["kind"] == "hologram"


class TestEmbeddings:
    def test_batches_are_timed_after_one_that_is_thrown_away(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark(
            "dep-1",
            params={"requests": 3, "batch_size": 4, "words": 12, "min_seconds": 0},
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
        assert results["tests"][0].keys() == {"seconds", "at", "tokens"}
        # Generated tokens are not what was measured.
        assert "throughput" not in results and "seconds_per_item" not in results

    def test_the_defaults_are_twenty_requests_of_sixteen_texts(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        # Each look at the clock is half a second on: twenty requests are
        # past the ten seconds, so the count is what ends the benchmark.
        clock = iter(n * 0.5 for n in range(10_000))
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: next(clock))
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        results = _finished(record["benchmark_id"])["results"]
        assert len(fake.sent("/v1/embeddings")) == 21
        assert results["settings"] == {"batch_size": 16, "words": 128}
        assert benchmarking.EMBEDDING_DEFAULTS["min_seconds"] == 10

    def test_a_fast_model_is_asked_until_the_node_has_been_read(
        self, store, engine, monkeypatch
    ):
        """bge-m3 answered twenty requests in a second on a GB10: one reading
        of the node, 0% busy and 12 W. Requests go on until ``min_seconds``."""
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        # A clock that moves 10 ms each time it is read: three reads a request.
        clock = iter(n * 0.01 for n in range(100_000))
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: next(clock))
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 2, "min_seconds": 1, "warmup": False}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _finished(record["benchmark_id"])["results"]
        sent = len(fake.sent("/v1/embeddings"))
        # Far more than the two asked for, and it ended: about a second's worth.
        assert 20 < sent < 60
        assert results["requests"] == sent

    def test_a_server_that_answers_in_no_time_still_ends(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        monkeypatch.setattr(benchmarking, "EMBEDDING_MAX_REQUESTS", 30)
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: 5.0)
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 2, "warmup": False}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        # The clock never moves, so only the cap ends it.
        assert len(fake.sent("/v1/embeddings")) == 30

    def test_tokens_a_second_is_not_guessed_when_the_server_counts_none(
        self, store, engine, monkeypatch
    ):
        engine(usage=False)
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark(
            "dep-1", params={"requests": 2, "warmup": False, "min_seconds": 0}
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
            "Popen",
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


class TestWhatAnOperatorReadsWhenItFails:
    """Each of these ended a real benchmark; the record must say which."""

    @pytest.mark.parametrize(
        ("serves", "params"),
        [("image", {}), ("video", {}), ("embedding", {"min_seconds": 0})],
    )
    def test_an_engine_that_is_not_there_is_named_by_its_address(
        self, store, engine, monkeypatch, serves, params
    ):
        engine(down=True)
        _run_of(
            monkeypatch,
            serves=serves,
            served_model="org/repo",
            port=8003,
            nodes=["10.0.0.7"],
        )
        record = benchmarking.create_benchmark("dep-1", params=params)

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error" and done["completed_at"]
        # The peer's address and the run's port: where to look.
        assert done["results"]["error"].startswith(
            "the engine at http://10.0.0.7:8003/v1 did not answer: "
        )
        assert "connection refused" in done["results"]["error"]

    def test_a_clip_job_with_no_id_is_not_polled(self, store, engine, monkeypatch):
        fake = engine(job="")
        _run_of(monkeypatch, serves="video", served_model="org/video")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert done["results"]["error"] == (
            "the engine accepted the clip but named no job"
        )
        assert [r.url.path for r in fake.requests if r.method == "GET"] == []

    def test_a_finished_clip_that_cannot_be_fetched_is_an_error(
        self, store, engine, monkeypatch
    ):
        engine(content_status=404)
        _run_of(monkeypatch, serves="video", served_model="org/video")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert done["results"]["error"] == (
            "the clip could not be fetched: 404 file is gone"
        )

    def test_fewer_embeddings_than_texts_is_not_timed_as_if_all_came_back(
        self, store, engine, monkeypatch
    ):
        engine(embeddings_short=1)
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        record = benchmarking.create_benchmark(
            "dep-1", params={"batch_size": 4, "min_seconds": 0}
        )

        benchmarking.execute_benchmark(record["benchmark_id"])

        done = _finished(record["benchmark_id"])
        assert done["status"] == "error"
        assert done["results"]["error"] == (
            "the engine answered 3 embeddings for 4 texts"
        )

    def test_a_failed_benchmark_is_not_a_summary_row(self, store, engine, monkeypatch):
        engine(picture_status=500)
        _run_of(monkeypatch, serves="image", served_model="org/repo")
        record = benchmarking.create_benchmark("dep-1", recipe_id="oci-klein")

        benchmarking.execute_benchmark(record["benchmark_id"])

        assert _finished(record["benchmark_id"])["status"] == "error"
        assert benchmarking.get_latest_by_recipe() == {}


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

        # They used to share no figure; now every kind carries the node's
        # memory and power, which would line up as if the runs were alike.
        with pytest.raises(ValueError, match="different kinds .chat, image."):
            benchmarking.compare_runs(["chat", "picture"])

    def test_runs_of_one_kind_are_still_compared(self, store):
        results = [
            {"kind": "image", "seconds_per_item": 2.0, "node_memory_peak_gb": 60.0},
            {"kind": "image", "seconds_per_item": 4.0, "node_memory_peak_gb": 90.0},
        ]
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
                    "results": result,
                }
                for bid, result in zip(("a", "b"), results)
            ]
        )
        benchmarking._reset_cache()

        groups = {
            g["group"]: {f["key"]: f for f in g["figures"]}
            for g in benchmarking.compare_runs(["a", "b"])["groups"]
        }

        # Seconds a picture: b took twice as long as the base, which is worse
        # although the number went up the way a speed going up would be good.
        seconds = groups["speed"]["seconds_per_item"]["values"]["b"]
        assert (seconds["percent"], seconds["verdict"]) == (100.0, "worse")
        assert "node_memory_peak_gb" in groups["node"]


# ── What the node did meanwhile ──────────────────────────────────────────────

HOST_KEYS = {
    "node_memory_peak_gb",
    "node_memory_rise_gb",
    "gpu_memory_peak_gb",
    "gpu_utilization_mean",
    "gpu_utilization_peak",
    "gpu_power_mean_w",
    "gpu_energy_wh_per_item",
    "gpu_energy_item",
    "host_samples",
}


def _reading(memory=50_000.0, busy=90.0, power=60.0, gpu_memory=None):
    return {
        "memory_mib": memory,
        "gpu_utilization": busy,
        "gpu_power_w": power,
        "gpu_memory_mib": gpu_memory,
    }


class _Sampled:
    """A sampler that has already run: what `_host_figures` is handed."""

    def __init__(self, samples, before=None, started=100.0, ended=160.0):
        self.samples = samples
        self.before = before
        self.started = started
        self.ended = ended


class TestHostFigures:
    def test_peak_rise_means_and_energy_for_each_request(self):
        host = _Sampled(
            [
                {"t": 101.0, **_reading(memory=51_200.0, busy=80.0, power=40.0)},
                {"t": 105.0, **_reading(memory=51_200.0, busy=80.0, power=40.0)},
                {"t": 111.0, **_reading(memory=61_440.0, busy=100.0, power=80.0)},
                {"t": 115.0, **_reading(memory=61_440.0, busy=100.0, power=80.0)},
            ],
            before=_reading(memory=40_960.0),
        )
        # Two requests of 9 s: the first saw 40 W, the second 80 W.
        results = {
            "tests": [{"seconds": 9.0, "at": 100.5}, {"seconds": 9.0, "at": 110.5}]
        }

        figures = benchmarking._host_figures(host, results, "image")

        assert figures == {
            "node_memory_peak_gb": 60.0,
            "node_memory_rise_gb": 20.0,
            # A GB10 reports no GPU memory: absent, not zero.
            "gpu_memory_peak_gb": None,
            "gpu_utilization_mean": 90.0,
            "gpu_utilization_peak": 100.0,
            "gpu_power_mean_w": 60.0,
            # (40 W + 80 W) / 2 for 9 s each = 0.15 Wh a picture.
            "gpu_energy_wh_per_item": 0.15,
            "gpu_energy_item": "picture",
            "host_samples": 4,
        }
        # The driver's clock is not kept: seconds since the benchmark began.
        assert [t["at"] for t in results["tests"]] == [0.5, 10.5]

    def test_a_node_that_did_not_answer_leaves_nothing_and_no_zero(self):
        results = {"tests": [{"seconds": 9.0, "at": 100.5}]}

        figures = benchmarking._host_figures(_Sampled([]), results, "video")

        assert set(figures) == HOST_KEYS
        assert figures["host_samples"] == 0 and figures["gpu_energy_item"] == "clip"
        assert all(
            figures[k] is None for k in HOST_KEYS - {"host_samples", "gpu_energy_item"}
        )

    def test_a_request_between_two_readings_takes_the_runs_mean_power(self):
        host = _Sampled(
            [{"t": t, **_reading(power=36.0)} for t in (101.0, 102.0, 103.0)]
        )
        results = {"tests": [{"seconds": 0.1, "at": 105.0, "tokens": 16}]}

        figures = benchmarking._host_figures(host, results, "embedding")

        assert figures["gpu_energy_wh_per_item"] == 0.001
        assert figures["gpu_energy_item"] == "request"

    def test_a_chat_benchmark_is_one_item_the_run(self):
        host = _Sampled(
            [{"t": t, **_reading(power=60.0)} for t in (101.0, 120.0, 140.0)],
            ended=160.0,
        )

        figures = benchmarking._host_figures(host, {"tests": [{}]}, "chat")

        # 60 W for the minute the tool ran.
        assert figures["gpu_energy_wh_per_item"] == 1.0
        assert figures["gpu_energy_item"] == "run"

    def test_too_few_readings_say_nothing_of_the_gpu(self):
        """One reading of a benchmark that was over in a second: the summary
        read 0% busy and 12 W for bge-m3. Memory is a level and stands."""
        host = _Sampled(
            [
                {"t": 101.0, **_reading(busy=0.0, power=12.0, gpu_memory=2_048.0)},
                {"t": 102.0, **_reading(busy=0.0, power=12.0, gpu_memory=2_048.0)},
            ],
            before=_reading(memory=49_000.0),
        )
        results = {"tests": [{"seconds": 0.05, "at": 101.2}]}

        figures = benchmarking._host_figures(host, results, "embedding")

        assert benchmarking.MIN_HOST_SAMPLES == 3
        assert figures["host_samples"] == 2
        for key in (
            "gpu_utilization_mean",
            "gpu_utilization_peak",
            "gpu_power_mean_w",
            "gpu_energy_wh_per_item",
        ):
            assert figures[key] is None, key
        assert figures["node_memory_peak_gb"] == 48.83
        assert figures["gpu_memory_peak_gb"] == 2.0

    def test_gpu_memory_is_a_figure_where_a_card_reports_it(self):
        host = _Sampled([{"t": 101.0, **_reading(gpu_memory=20_480.0)}])

        figures = benchmarking._host_figures(host, {}, "chat")

        assert figures["gpu_memory_peak_gb"] == 20.0


class TestReadingTheNode:
    def _block(self, **fields):
        return {
            "reachable": True,
            "cpu": {"total": 122_000, "available": 22_000, "used": 99_000},
            "gpu": [
                {
                    "utilization": 96,
                    "power_draw": 71.5,
                    "memory_supported": False,
                    "memory_used": 0,
                }
            ],
            **fields,
        }

    def test_the_node_rank_zero_is_on_is_asked_through_its_agent(self, monkeypatch):
        asked = []
        monkeypatch.setattr(
            tools_pkg.node_service, "node_for", lambda address: f"node:{address}"
        )
        monkeypatch.setattr(
            tools_pkg.node_stats,
            "for_node",
            lambda node: asked.append(node) or self._block(),
        )
        run = {
            "nodes": ["10.0.0.9", "10.0.0.7"],
            "ranks": [{"node": "10.0.0.9"}, {"node": "10.0.0.7", "is_head": True}],
        }

        reading = benchmarking._read_host(benchmarking._head_node(run))

        assert asked == ["node:10.0.0.7"]
        assert reading == {
            # What the node has given out: total less available.
            "memory_mib": 100_000.0,
            "gpu_utilization": 96.0,
            "gpu_power_w": 71.5,
            "gpu_memory_mib": None,
        }

    def test_a_run_that_names_no_node_is_on_this_machine(self, monkeypatch):
        monkeypatch.setattr(tools_pkg.node_service, "control_node", lambda: "control")
        asked = []
        monkeypatch.setattr(
            tools_pkg.node_stats,
            "for_node",
            lambda node: asked.append(node)
            or self._block(
                gpu=[
                    {
                        "utilization": None,
                        "power_draw": None,
                        "memory_supported": True,
                        "memory_used": 4096,
                    }
                ]
            ),
        )

        reading = benchmarking._read_host(benchmarking._head_node({}))

        assert asked == ["control"]
        assert reading["gpu_memory_mib"] == 4096.0
        assert reading["gpu_utilization"] is None and reading["gpu_power_w"] is None

    def test_a_card_that_reports_no_memory_is_read_off_its_processes(self, monkeypatch):
        monkeypatch.setattr(tools_pkg.node_service, "control_node", lambda: "control")
        monkeypatch.setattr(
            tools_pkg.node_stats,
            "for_node",
            lambda node: self._block(
                processes=[{"used_memory": 52_612}, {"used_memory": 1_000}]
            ),
        )

        reading = benchmarking._read_host("")

        assert reading["gpu_memory_mib"] == 53_612.0

    def test_a_node_with_no_gpu_reads_its_memory_and_nothing_of_a_gpu(
        self, monkeypatch
    ):
        """A control node with no GPU, or a card whose driver answers nothing:
        the memory the node gave out is still a figure, and the GPU's are
        absent rather than zero."""
        monkeypatch.setattr(tools_pkg.node_service, "control_node", lambda: "control")
        monkeypatch.setattr(
            tools_pkg.node_stats,
            "for_node",
            lambda node: self._block(gpu=[], processes=[]),
        )

        reading = benchmarking._read_host("")

        assert reading == {
            "memory_mib": 100_000.0,
            "gpu_utilization": None,
            "gpu_power_w": None,
            "gpu_memory_mib": None,
        }
        host = _Sampled([{"t": 100.0 + n, **reading} for n in range(4)])
        figures = benchmarking._host_figures(host, {}, "image")
        assert figures["node_memory_peak_gb"] == 97.66
        assert figures["host_samples"] == 4
        for key in ("gpu_utilization_mean", "gpu_power_mean_w", "gpu_memory_peak_gb"):
            assert figures[key] is None, key
        assert figures["gpu_energy_wh_per_item"] is None

    def test_an_unreachable_node_is_no_reading(self, monkeypatch):
        monkeypatch.setattr(tools_pkg.node_service, "control_node", lambda: "control")
        monkeypatch.setattr(
            tools_pkg.node_stats,
            "for_node",
            lambda node: {"reachable": False, "error": "no stream"},
        )

        assert benchmarking._read_host("") is None

    def test_a_reading_that_raises_never_fails_the_benchmark(self, monkeypatch):
        def broken(_address):
            raise OSError("agent gone")

        monkeypatch.setattr(benchmarking, "_read_host", broken)

        with benchmarking._HostSampler("10.0.0.7", interval=0.01) as host:
            pass

        assert host.before is None and host.samples == []


class TestMeasuredWhileItRuns:
    def test_a_picture_benchmark_carries_what_the_node_did(
        self, store, engine, monkeypatch
    ):
        engine()
        _run_of(
            monkeypatch,
            serves="image",
            served_model="org/repo",
            nodes=["10.0.0.7"],
            started_at="2026-12-08T10:00:00+00:00",
            ready_at="2026-12-08T10:01:35.5+00:00",
        )
        asked = []
        monkeypatch.setattr(
            benchmarking,
            "_read_host",
            lambda address: asked.append(address) or _reading(),
        )
        # The stand-in engine answers in no time; one reading is taken as said.
        monkeypatch.setattr(benchmarking, "MIN_HOST_SAMPLES", 1)
        record = benchmarking.create_benchmark("dep-1", params={"steps": 4})

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _finished(record["benchmark_id"])["results"]
        assert set(asked) == {"10.0.0.7"}
        assert HOST_KEYS <= set(results)
        assert results["host_samples"] >= 1
        assert results["node_memory_peak_gb"] == 48.83
        assert results["node_memory_rise_gb"] == 0.0
        assert results["gpu_power_mean_w"] == 60.0
        assert results["ready_seconds"] == 95.5
        assert all(0 <= t["at"] < 60 for t in results["tests"])
        # Derived from what was asked for: 1024x1024 and four steps.
        # (the stand-in engine answers in no time, so the speeds are only named)
        assert {"megapixels_per_second", "seconds_per_step"} <= set(results)

    def test_a_run_with_no_ready_time_has_no_time_to_ready(
        self, store, engine, monkeypatch
    ):
        engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
        record = benchmarking.create_benchmark("dep-1", params={"requests": 2})

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _finished(record["benchmark_id"])["results"]
        assert results["ready_seconds"] is None
        assert results["node_memory_peak_gb"] is None
        assert results["gpu_energy_wh_per_item"] is None
        assert results["gpu_energy_item"] == "request"


class TestDerivedSpeeds:
    def test_a_picture_megapixels_a_second_and_seconds_a_step(self):
        speeds = benchmarking._media_speeds(
            "image", {"size": "1024x1024", "steps": 4}, [], 2.0
        )

        assert speeds == {"seconds_per_step": 0.5, "megapixels_per_second": 0.524}

    def test_steps_left_to_the_server_are_not_guessed(self):
        speeds = benchmarking._media_speeds("image", {"size": "auto"}, [], 2.0)

        assert speeds == {"seconds_per_step": None, "megapixels_per_second": None}

    def test_a_clip_asked_for_in_frames_and_a_rate(self):
        speeds = benchmarking._media_speeds(
            "video", {"num_frames": 48, "fps": 24}, [], 96.0
        )

        assert speeds["clip_seconds"] == 2.0 and speeds["clip_frames"] == 48
        assert speeds["compute_seconds_per_clip_second"] == 48.0
        assert speeds["frames_per_second"] == 0.5

    def test_a_clip_asked_for_in_seconds_has_frames_only_if_the_server_says(
        self, store, engine, monkeypatch
    ):
        assert benchmarking._media_speeds("video", {"seconds": 3}, [{}], 60.0) == {
            "seconds_per_step": None,
            "clip_size": None,
            "clip_seconds": 3,
            "clip_frames": None,
            "compute_seconds_per_clip_second": 20.0,
            "frames_per_second": None,
        }

        # A finished job that names its rate: the frames follow from it.
        engine(said={"seconds": "3", "fps": 16})
        _run_of(monkeypatch, serves="video", served_model="org/video")
        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _finished(record["benchmark_id"])["results"]
        assert results["tests"][0]["clip"] == {"seconds": 3.0, "fps": 16.0}
        assert results["clip_frames"] == 48 and results["clip_seconds"] == 3


def _box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _mp4(width=832, height=480, frames=65, timescale=12288, per_frame=512) -> bytes:
    """The boxes `_clip_facts` reads, laid out as an encoder lays them: a
    sound track first, then the video track, the sample table last."""

    def track(handler: bytes, w: int, h: int, count: int) -> bytes:
        tkhd = _box(b"tkhd", bytes(76) + struct.pack(">II", w << 16, h << 16))
        mdhd = _box(
            b"mdhd", bytes(12) + struct.pack(">II", timescale, count * per_frame)
        )
        hdlr = _box(b"hdlr", bytes(8) + handler + bytes(12))
        stts = _box(b"stts", bytes(4) + struct.pack(">III", 1, count, per_frame))
        stbl = _box(b"stbl", _box(b"stsd", bytes(8)) + stts)
        return _box(b"trak", tkhd + _box(b"mdia", mdhd + hdlr + _box(b"minf", stbl)))

    moov = _box(
        b"moov",
        _box(b"mvhd", bytes(100))
        + track(b"soun", 0, 0, 999)
        + track(b"vide", width, height, frames),
    )
    return _box(b"ftyp", b"isom" + bytes(4)) + _box(b"mdat", bytes(64)) + moov


class TestWhatTheClipSays:
    def test_frame_size_frames_seconds_and_rate_are_read_off_the_video_track(self):
        # LTX-2.5 on SGLang, three seconds asked for: 65 frames at 24 a second.
        assert benchmarking._clip_facts(_mp4()) == {
            "size": "832x480",
            "seconds": pytest.approx(65 / 24),
            "num_frames": 65,
            "fps": 24.0,
        }

    @pytest.mark.parametrize(
        "data",
        [b"", b"m" * 1234, _mp4()[:200], _box(b"moov", _box(b"trak", b"\x00" * 5))],
    )
    def test_what_is_not_a_clip_it_follows_says_nothing(self, data):
        assert benchmarking._clip_facts(data) == {}

    def test_a_clip_asked_for_in_seconds_is_measured_by_what_was_made(
        self, store, engine, monkeypatch
    ):
        """The summary's Size, frames and frames a second were dashes for a
        clip asked for in seconds; the file says what the engine chose."""
        # The job repeats the three seconds asked for; the file has 2.7.
        engine(said={"seconds": "3"}, clip=_mp4())
        _run_of(monkeypatch, serves="video", served_model="org/video")
        record = benchmarking.create_benchmark("dep-1")

        benchmarking.execute_benchmark(record["benchmark_id"])

        results = _finished(record["benchmark_id"])["results"]
        assert results["settings"] == {"seconds": 3}  # what was asked, as asked
        assert results["clip_size"] == "832x480"
        assert results["clip_frames"] == 65
        assert results["clip_seconds"] == 2.71
        assert results["tests"][0]["clip"]["fps"] == 24.0

    def test_a_size_that_was_asked_for_stands_when_the_clip_names_none(self):
        speeds = benchmarking._media_speeds(
            "video", {"seconds": 3, "size": "1280x704"}, [{}], 60.0
        )

        assert speeds["clip_size"] == "1280x704"


def _done(benchmark_id, recipe_id, started_at, engine=None, status="completed"):
    results = {"kind": "image", "seconds_per_item": 4.0}
    if engine:
        results["engine"] = engine
    return {
        "benchmark_id": benchmark_id,
        "recipe_id": recipe_id,
        "status": status,
        "started_at": started_at,
        "results": results,
    }


class TestSummaryRows:
    def test_a_recipe_measured_on_two_engines_is_two_rows(self):
        """FLUX.2 klein 9B ran on SGLang and then on vLLM-Omni; the summary
        showed the second and the first was gone."""
        rows = benchmarking.latest_rows(
            [
                _done("a", "oci-klein", "2026-12-08T10:00", "sglang-diffusion"),
                _done("b", "oci-klein", "2026-12-08T11:00", "vllm-omni"),
                _done("c", "oci-klein", "2026-12-08T09:00", "vllm-omni"),
                _done("d", "oci-other", "2026-12-08T08:00", "vllm-omni"),
            ]
        )

        assert {key: b["benchmark_id"] for key, b in rows.items()} == {
            # The newest of a recipe keeps the recipe's id as its key.
            "oci-klein": "b",
            "oci-klein@sglang-diffusion": "a",
            "oci-other": "d",
        }

    def test_a_result_from_before_engines_were_named_stands_alone_only(self):
        old = _done("old", "oci-klein", "2026-12-07T10:00")

        assert list(benchmarking.latest_rows([old])) == ["oci-klein"]
        rows = benchmarking.latest_rows(
            [old, _done("new", "oci-klein", "2026-12-08T10:00", "vllm-omni")]
        )
        assert {key: b["benchmark_id"] for key, b in rows.items()} == {
            "oci-klein": "new"
        }

    def test_only_completed_results_of_a_named_recipe_are_rows(self):
        rows = benchmarking.latest_rows(
            [
                _done("x", "", "2026-12-08T10:00", "vllm"),
                _done("y", "r", "2026-12-08T10:00", "vllm", status="error"),
                {"benchmark_id": "z", "recipe_id": "r", "status": "completed"},
            ]
        )

        assert rows == {}

    def test_the_result_names_the_engine_the_run_is_on(
        self, store, engine, monkeypatch
    ):
        engine()
        _run_of(
            monkeypatch, serves="image", served_model="org/repo", engine="vllm-omni"
        )
        record = benchmarking.create_benchmark("dep-1", recipe_id="oci-klein")
        benchmarking.execute_benchmark(record["benchmark_id"])

        assert _finished(record["benchmark_id"])["results"]["engine"] == "vllm-omni"
        assert list(benchmarking.get_latest_by_recipe()) == ["oci-klein"]

    def test_a_run_whose_record_names_no_engine_leaves_it_out(
        self, store, engine, monkeypatch
    ):
        engine()
        _run_of(monkeypatch, serves="image", served_model="org/repo")
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])

        assert "engine" not in _finished(record["benchmark_id"])["results"]

    def test_the_simulation_rows_follow_the_same_rule(self):
        assert _SIM_BENCHMARKING.latest_rows is benchmarking.latest_rows


class TestTheSimulationAnswersTheSameKeys:
    @pytest.mark.parametrize("kind", ["image", "video"])
    def test_media(self, kind, store, engine, monkeypatch):
        engine()
        _run_of(monkeypatch, serves=kind, served_model="org/repo")
        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        real = _finished(record["benchmark_id"])["results"]

        canned = _SIM_BENCHMARKING._media_results(kind, {})

        assert set(canned) == set(real)

    def test_embedding(self, store, engine, monkeypatch):
        engine()
        _run_of(monkeypatch, serves="embedding", served_model="org/embed")
        monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        real = _finished(record["benchmark_id"])["results"]

        assert set(_SIM_BENCHMARKING._embedding_results({})) == set(real)
