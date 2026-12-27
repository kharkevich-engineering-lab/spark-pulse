"""The speech and transcription benchmarks of the REAL ``benchmarking`` module.

A speech run is timed through ``/v1/audio/speech`` and a transcription run
through ``/v1/audio/transcriptions`` (or a chat completion carrying the audio,
for a recogniser served as a chat model). The engine here is an
``httpx.MockTransport`` answering the shapes vLLM-Omni and vLLM answered on a
GB10 in December 2026.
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
def _keep_simulation_binding(monkeypatch):
    monkeypatch.setattr(benchmarking, "_read_host", lambda address: None)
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


def wav(seconds: float, rate: int = 24000, data_size: int | None = None) -> bytes:
    """A 16-bit mono WAV of silence, ``seconds`` long."""
    frames = int(seconds * rate)
    data = b"\0\0" * frames
    size = len(data) if data_size is None else data_size
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<I", 16)
        + fmt
        + b"data"
        + struct.pack("<I", size)
        + data
    )


class _Engine:
    """A stand-in audio engine: records every request and answers as told."""

    def __init__(
        self,
        *,
        voices=("vivian", "ryan"),
        speech_status=200,
        heard="The Northern Marianas emergency management office said that "
        "there were no damages reported in the nation.",
        transcriptions_status=200,
        stream_status=200,
        song_polls=1,
        song_status=1,
        clone_only=False,
    ):
        self.clone_only = clone_only
        self.song_polls = song_polls
        self.song_status = song_status
        self._polls = 0
        self.voices = voices
        self.speech_status = speech_status
        self.heard = heard
        self.transcriptions_status = transcriptions_status
        self.stream_status = stream_status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "listed/model"}]})
        if path == "/v1/audio/voices":
            if self.voices is None:
                return httpx.Response(404, text="no such route")
            return httpx.Response(200, json={"voices": list(self.voices)})
        if path == "/v1/audio/speech":
            body = json.loads(request.content)
            if body.get("stream"):
                if self.stream_status != 200:
                    return httpx.Response(self.stream_status, text="no streaming")
                return httpx.Response(200, content=b"\1\2" * 100)
            if self.speech_status != 200:
                return httpx.Response(self.speech_status, text="voice is required")
            if self.clone_only and body.get("task_type") != "Base":
                return httpx.Response(
                    400,
                    text="Qwen3-TTS Base checkpoint does not support "
                    "task_type='CustomVoice'. Use task_type='Base'",
                )
            if "instructions" in body:  # a song through the speech API
                return httpx.Response(
                    200, content=wav(body["max_new_tokens"] / 25 + 0.5, 44100)
                )
            return httpx.Response(200, content=wav(2.0 + 0.5 * len(body["input"]) / 80))
        if path == "/v1/audio/transcriptions":
            if self.transcriptions_status != 200:
                return httpx.Response(self.transcriptions_status, text="Not Found")
            return httpx.Response(200, json={"text": self.heard})
        if path == "/release_task":
            return httpx.Response(200, json={"data": {"task_id": "t-1"}})
        if path == "/query_result":
            self._polls += 1
            if self._polls <= self.song_polls:
                return httpx.Response(200, json={"data": [{"status": 0}]})
            item = {
                "status": self.song_status,
                "result": json.dumps([{"file": "/v1/audio?path=x.wav"}]),
            }
            return httpx.Response(200, json={"data": [item]})
        if path == "/v1/audio" and request.url.params.get("path") == "x.wav":
            return httpx.Response(200, content=wav(29.6, 48000))
        if path == "/v1/chat/completions":
            return httpx.Response(
                200, json={"choices": [{"message": {"content": self.heard}}]}
            )
        return httpx.Response(404, text="no such route")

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


def _run_of(monkeypatch, **fields):
    record = {"id": "dep-1", "port": 8000, "model": "org/repo", **fields}
    monkeypatch.setattr(tools_pkg.deploy_dispatch, "get_deployment", lambda _id: record)


def _bench(monkeypatch, serves, params=None):
    _run_of(monkeypatch, serves=serves, served_model="org/voice")
    record = benchmarking.create_benchmark("dep-1", params=params or {})
    benchmarking.execute_benchmark(record["benchmark_id"])
    return benchmarking.get_benchmark(record["benchmark_id"])


class TestWav:
    def test_length_and_rate_are_read_off_the_header(self):
        assert benchmarking._wav_facts(wav(1.5, 16000)) == {
            "seconds": 1.5,
            "sample_rate": 16000,
        }

    @pytest.mark.parametrize("size", [0, 0xFFFFFFFF])
    def test_a_streamed_size_counts_the_bytes_that_came(self, size):
        assert benchmarking._wav_facts(wav(2.0, data_size=size))["seconds"] == 2.0

    def test_what_is_not_a_wav_says_nothing(self):
        assert benchmarking._wav_facts(b"ID3 mp3 bytes") == {}

    def test_the_packaged_recordings_are_what_their_texts_say(self):
        clips = benchmarking.bench_audio()
        assert sorted(clips) == ["en", "ru"]
        for clip in clips.values():
            facts = benchmarking._wav_facts(open(clip["path"], "rb").read())
            assert 10 <= facts["seconds"] <= 15
            assert facts["sample_rate"] == 16000
            assert clip["text"]


class TestWordErrorRate:
    def test_case_and_punctuation_do_not_count(self):
        assert benchmarking.word_error_rate("Hello, World!", "hello world") == 0

    def test_a_wrong_missing_and_extra_word_each_count_once(self):
        assert benchmarking.word_error_rate("a b c d", "a x c") == 0.5
        assert benchmarking.word_error_rate("a b", "a b c") == 0.5


class TestSpeech:
    def test_phrases_are_timed_against_the_speech_they_made(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        done = _bench(monkeypatch, "speech")
        assert done["status"] == "completed", done["results"]
        r = done["results"]
        assert r["kind"] == "speech"
        assert r["items"] == 8
        assert len(fake.sent("/v1/audio/speech")) == 8 + 1 + 1  # warm-up, stream
        assert r["audio_seconds"] > 2
        assert r["compute_seconds_per_audio_second"] == pytest.approx(
            r["seconds_per_item"] / r["audio_seconds"],
            abs=0.001,  # both sides are rounded to a millisecond
        )
        assert r["sample_rate"] == 24000
        assert r["first_audio_seconds"] is not None
        # A server that lists voices is given its first.
        sent = json.loads(fake.sent("/v1/audio/speech")[0].content)
        assert sent["voice"] == "vivian"
        assert sent["model"] == "org/voice"
        assert "language" not in sent
        # Both default phrases are spoken, English and Russian.
        inputs = {json.loads(q.content)["input"] for q in fake.sent("/v1/audio/speech")}
        assert set(benchmarking.SPEECH_TEXTS) <= inputs

    def test_what_was_asked_is_sent_and_said(self, store, engine, monkeypatch):
        fake = engine()
        done = _bench(
            monkeypatch,
            "speech",
            {
                "requests": 2,
                "warmup": False,
                "stream": False,
                "voice": "ryan",
                "language": "Russian",
                "text": "Привет",
            },
        )
        r = done["results"]
        assert len(fake.sent("/v1/audio/speech")) == 2
        sent = json.loads(fake.sent("/v1/audio/speech")[0].content)
        assert (sent["voice"], sent["language"], sent["input"]) == (
            "ryan",
            "Russian",
            "Привет",
        )
        assert r["first_audio_seconds"] is None
        assert r["settings"]["stream"] is False
        assert r["prompt"] == "Привет"

    def test_a_server_with_no_voice_list_is_sent_none(self, store, engine, monkeypatch):
        fake = engine(voices=None)
        _bench(monkeypatch, "speech", {"requests": 1, "warmup": False, "stream": False})
        assert "voice" not in json.loads(fake.sent("/v1/audio/speech")[0].content)

    def test_a_refusal_fails_the_benchmark_with_the_engines_words(
        self, store, engine, monkeypatch
    ):
        engine(speech_status=400)
        done = _bench(monkeypatch, "speech")
        assert done["status"] == "error"
        assert "voice is required" in done["results"]["error"]

    def test_a_model_that_only_clones_is_given_the_packaged_voice_to_copy(
        self, store, engine, monkeypatch
    ):
        fake = engine(clone_only=True)
        done = _bench(monkeypatch, "speech", {"requests": 2, "stream": False})
        assert done["status"] == "completed", done["results"]
        r = done["results"]
        assert r["items"] == 2
        assert r["settings"]["task_type"] == "Base"
        assert r["settings"]["ref_audio"] == "packaged en.wav"
        assert "voice" not in r["settings"]
        sent = [json.loads(q.content) for q in fake.sent("/v1/audio/speech")]
        assert "voice" in sent[0] and "task_type" not in sent[0]  # the refused try
        for later in sent[1:]:
            assert later["task_type"] == "Base"
            assert later["ref_audio"].startswith("data:audio/wav;base64,")
            assert later["ref_text"].startswith("The Northern Marianas")
            assert "voice" not in later

    def test_a_named_voice_is_not_swapped_for_a_copy(self, store, engine, monkeypatch):
        engine(clone_only=True)
        done = _bench(monkeypatch, "speech", {"voice": "vivian", "stream": False})
        assert done["status"] == "error"
        assert "task_type" in done["results"]["error"]

    def test_a_server_that_cannot_stream_still_has_its_figures(
        self, store, engine, monkeypatch
    ):
        engine(stream_status=400)
        r = _bench(monkeypatch, "speech", {"requests": 1})["results"]
        assert r["first_audio_seconds"] is None
        assert "no streaming" in r["stream_error"]
        assert r["seconds_per_item"] is not None


class TestTranscription:
    @pytest.fixture(autouse=True)
    def _no_minimum(self, monkeypatch):
        """The fake engine answers at once; ten seconds of it would be ten
        thousand requests. The tests that are about the minimum set it."""
        monkeypatch.setitem(benchmarking.TRANSCRIPTION_DEFAULTS, "min_seconds", 0)

    def test_a_fast_recogniser_is_asked_until_the_node_has_been_read(
        self, store, engine, monkeypatch
    ):
        """Whisper turbo transcribed ten clips in 1.4 s on a GB10: two readings
        of the node and no GPU figures. Requests go on until ``min_seconds``."""
        fake = engine()
        # A clock that moves 10 ms each time it is read.
        clock = iter(n * 0.01 for n in range(100_000))
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: next(clock))
        r = _bench(
            monkeypatch,
            "transcription",
            {"requests": 2, "min_seconds": 1, "warmup": False, "api": "transcriptions"},
        )["results"]
        sent = len(fake.sent("/v1/audio/transcriptions"))
        assert 10 < sent < 60
        assert r["items"] == sent
        assert r["settings"]["min_seconds"] == 1

    def test_a_recogniser_that_answers_in_no_time_still_ends(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        monkeypatch.setattr(benchmarking, "TRANSCRIPTION_MAX_REQUESTS", 30)
        monkeypatch.setattr(benchmarking.time, "monotonic", lambda: 5.0)
        _bench(
            monkeypatch,
            "transcription",
            {
                "requests": 2,
                "min_seconds": 10,
                "warmup": False,
                "api": "transcriptions",
            },
        )
        assert len(fake.sent("/v1/audio/transcriptions")) == 30

    def test_the_default_minimum_is_ten_seconds(self, monkeypatch):
        monkeypatch.undo()
        assert benchmarking.TRANSCRIPTION_DEFAULTS["min_seconds"] == 10

    def test_a_recording_is_transcribed_and_scored(self, store, engine, monkeypatch):
        fake = engine()
        done = _bench(monkeypatch, "transcription")
        assert done["status"] == "completed", done["results"]
        r = done["results"]
        assert r["kind"] == "transcription"
        assert r["api"] == "transcriptions"
        assert r["word_error_rate"] == 0
        assert r["items"] == 10
        assert 10 <= r["audio_seconds"] <= 15
        # The `auto` probe, the warm-up and ten timed requests.
        assert len(fake.sent("/v1/audio/transcriptions")) == 12
        assert not fake.sent("/v1/chat/completions")
        form = fake.sent("/v1/audio/transcriptions")[0].content
        assert b'name="language"\r\n\r\nen' in form

    def test_a_chat_served_recogniser_is_asked_by_chat(
        self, store, engine, monkeypatch
    ):
        """Nemotron 3.5 Transcribe answers no transcriptions route: `auto` asks
        a chat completion carrying the audio, and the result says so."""
        fake = engine(transcriptions_status=404)
        r = _bench(monkeypatch, "transcription", {"language": "ru"})["results"]
        assert r["api"] == "chat"
        body = json.loads(fake.sent("/v1/chat/completions")[0].content)
        parts = body["messages"][0]["content"]
        assert parts[1]["audio_url"]["url"].startswith("data:audio/wav;base64,")
        assert "Language: Russian" in parts[0]["text"]
        # The English answer to a Russian recording is all wrong.
        assert r["word_error_rate"] > 1  # more words heard than said, none right

    def test_an_error_that_is_not_about_the_route_is_not_retried(
        self, store, engine, monkeypatch
    ):
        engine(transcriptions_status=500)
        done = _bench(monkeypatch, "transcription")
        assert done["status"] == "error"
        assert "500" in done["results"]["error"]

    def test_a_language_with_no_recording_is_refused_by_name(
        self, store, engine, monkeypatch
    ):
        engine()
        done = _bench(monkeypatch, "transcription", {"language": "de"})
        assert done["status"] == "error"
        assert "no packaged recording in de" in done["results"]["error"]
        assert "en, ru" in done["results"]["error"]

    def test_an_api_asked_for_is_the_one_used(self, store, engine, monkeypatch):
        fake = engine()
        r = _bench(monkeypatch, "transcription", {"api": "chat", "requests": 1})[
            "results"
        ]
        assert r["api"] == "chat"
        assert not fake.sent("/v1/audio/transcriptions")


class TestMusic:
    def test_a_song_through_the_speech_api_is_timed_against_its_length(
        self, store, engine, monkeypatch
    ):
        """MiniMax Music 3 on vLLM-Omni: lyrics in `input`, the style in
        `instructions`, the length as audio frames at 25 a second."""
        fake = engine()
        done = _bench(monkeypatch, "music")
        assert done["status"] == "completed", done["results"]
        r = done["results"]
        assert (r["kind"], r["api"], r["items"]) == ("music", "speech", 1)
        body = json.loads(fake.sent("/v1/audio/speech")[0].content)
        assert body["max_new_tokens"] == 30 * 25
        assert body["input"].startswith("[Verse]")
        assert body["instructions"] == benchmarking.MUSIC_DEFAULTS["prompt"]
        # What came back, not what was asked: 30.5 s.
        assert r["audio_seconds"] == 30.5
        assert r["settings"] == {"seconds": 30, "instrumental": False, "api": "speech"}
        assert r["warmup_seconds"] is None

    def test_an_instrumental_is_asked_for_with_no_lyrics(
        self, store, engine, monkeypatch
    ):
        fake = engine()
        r = _bench(monkeypatch, "music", {"lyrics": "", "seconds": 10})["results"]
        body = json.loads(fake.sent("/v1/audio/speech")[0].content)
        assert "[Instrumental]" in body["input"]
        assert r["settings"]["instrumental"] is True

    def test_a_song_on_ace_step_is_a_job_at_its_root(self, store, engine, monkeypatch):
        fake = engine(song_polls=2)
        monkeypatch.setattr(benchmarking.time, "sleep", lambda _s: None)
        _run_of(monkeypatch, serves="music", engine="ace-step", port=8001)
        record = benchmarking.create_benchmark("dep-1")
        benchmarking.execute_benchmark(record["benchmark_id"])
        done = benchmarking.get_benchmark(record["benchmark_id"])
        assert done["status"] == "completed", done["results"]
        r = done["results"]
        assert r["api"] == "task"
        # Warmed up by default: the first song loads its models.
        assert r["warmup_seconds"] is not None
        assert len(fake.sent("/release_task")) == 2
        body = json.loads(fake.sent("/release_task")[0].content)
        assert body["audio_duration"] == 30
        assert body["lyrics"].startswith("[Verse]")
        assert r["audio_seconds"] == 29.6
        assert not fake.sent("/v1/audio/speech")

    def test_a_failed_song_job_says_so(self, store, engine, monkeypatch):
        engine(song_status=2)
        monkeypatch.setattr(benchmarking.time, "sleep", lambda _s: None)
        _run_of(monkeypatch, serves="music", engine="ace-step", port=8001)
        record = benchmarking.create_benchmark("dep-1", params={"warmup": False})
        benchmarking.execute_benchmark(record["benchmark_id"])
        done = benchmarking.get_benchmark(record["benchmark_id"])
        assert done["status"] == "error"
        assert "the song failed" in done["results"]["error"]


class TestTheSimulationAnswersTheSameKeys:
    @pytest.mark.parametrize("kind", ["speech", "transcription", "music"])
    def test_canned_results_carry_every_key_the_driver_does(self, kind):
        from spark_pulse.mock import benchmarking as mock

        canned = mock._AUDIO_RESULTS[kind]({})
        for key in (
            "seconds_per_item",
            "audio_seconds",
            "compute_seconds_per_audio_second",
            "node_memory_peak_gb",
            "gpu_energy_item",
        ):
            assert key in canned
        extra = {
            "speech": ("first_audio_seconds", "sample_rate"),
            "transcription": ("api", "word_error_rate"),
            "music": ("api",),
        }[kind]
        for key in extra:
            assert canned[key] is not None
