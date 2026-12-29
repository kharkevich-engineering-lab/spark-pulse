"""The Playground API, against the simulated engine.

The simulation swaps the transport, so every route here runs the real request
building, bounds and verdicts against an engine that answers like the real ones.
"""

from __future__ import annotations

import json
import asyncio
import base64
from unittest.mock import PropertyMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.mock import playground_engine
from spark_pulse.tools import playground as pg


def _run(kind="chat", **over):
    return {
        "id": f"run-{kind}",
        "name": f"{kind}-model",
        "recipe_id": "r",
        "serves": kind,
        "status": "running",
        "ready_at": "2026-12-01T10:00:00+00:00",
        "port": 8000,
        "served_model": "org/model",
        "nodes": ["spark-01"],
        "engine": "vllm",
        **over,
    }


@pytest.fixture(autouse=True)
def on():
    with patch.object(
        type(config), "playground_enabled", new_callable=PropertyMock, return_value=True
    ):
        yield


@pytest.fixture
def runs():
    """The runs the control plane reports; tests fill it."""
    held: dict[str, dict] = {}
    with (
        patch.object(
            tools.deploy_dispatch,
            "get_deployment",
            side_effect=lambda rid: held.get(rid),
        ),
        patch.object(
            tools.deploy_dispatch,
            "list_deployments",
            side_effect=lambda: list(held.values()),
        ),
    ):
        yield held


@pytest.fixture
def client():
    return TestClient(create_app(), raise_server_exceptions=True)


def _with(runs, kind="chat", **over):
    record = _run(kind, **over)
    runs[record["id"]] = record
    return f"/api/playground/{record['id']}"


class TestWhichRuns:
    def test_only_ready_runs_are_listed_with_their_kind_and_support(self, client, runs):
        _with(runs, "chat")
        _with(runs, "video")
        _with(runs, "image", status="pulling", ready_at=None)

        listed = {r["kind"]: r for r in client.get("/api/playground/runs").json()}

        assert set(listed) == {"chat", "video"}
        assert listed["chat"]["supported"] is True
        assert (
            listed["video"]["supported"] is False and listed["video"]["later"] is True
        )
        assert listed["chat"]["node"] == "spark-01"

    def test_off_is_refused_naming_where_to_turn_it_on(self, client, runs):
        base = _with(runs)
        with patch.object(
            type(config),
            "playground_enabled",
            new_callable=PropertyMock,
            return_value=False,
        ):
            r = client.post(f"{base}/check")
        assert r.status_code == 409 and "Settings" in r.json()["detail"]

    def test_unknown_not_ready_wrong_kind_and_later_kinds_are_refused(
        self, client, runs
    ):
        assert client.post("/api/playground/nope/check").status_code == 404
        base = _with(runs, "chat", ready_at=None)
        assert "not ready" in client.post(f"{base}/check").json()["detail"]
        base = _with(runs, "embedding")
        r = client.post(
            f"{base}/chat", json={"messages": [{"role": "user", "content": "x"}]}
        )
        assert r.status_code == 409 and "embedding" in r.json()["detail"]
        base = _with(runs, "music")
        assert "long job" in client.post(f"{base}/check").json()["detail"]


class TestChat:
    def test_the_stream_passes_through_with_thinking_and_usage(self, client, runs):
        base = _with(runs)
        with client.stream(
            "POST",
            f"{base}/chat",
            json={"messages": [{"role": "user", "content": "hi"}]},
        ) as r:
            text = "".join(r.iter_text())
        assert r.status_code == 200
        assert "reasoning_content" in text and '"content"' in text
        assert '"usage"' in text and "[DONE]" in text

    def test_thinking_off_is_sent_and_nothing_else_is_passed_on(self, runs):
        target = pg.resolve(_with(runs).rsplit("/", 1)[1])
        body = pg.chat_body(
            target,
            [{"role": "user", "content": "x"}],
            max_tokens=10,
            temperature=0.2,
            thinking=False,
        )
        assert body["chat_template_kwargs"] == {"enable_thinking": False}
        assert set(body) == {
            "model",
            "messages",
            "stream",
            "stream_options",
            "max_tokens",
            "temperature",
            "chat_template_kwargs",
        }

    @pytest.mark.parametrize(
        "bad",
        [
            {"messages": []},
            {"messages": [{"role": "tool", "content": "x"}]},
            {"messages": [{"role": "user", "content": "x"}], "max_tokens": 10**6},
            {"messages": [{"role": "user", "content": "x"}], "host": "evil:1"},
            {"messages": [{"role": "user", "content": "x"}], "temperature": 9},
        ],
    )
    def test_requests_are_bounded_and_typed(self, client, runs, bad):
        base = _with(runs)
        assert client.post(f"{base}/chat", json=bad).status_code == 422

    def test_a_remote_picture_is_refused_a_data_one_is_taken(self, client, runs):
        base = _with(runs)

        def ask(url):
            return client.post(
                f"{base}/chat",
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "what"},
                                {"type": "image_url", "image_url": {"url": url}},
                            ],
                        }
                    ]
                },
            )

        assert ask("http://evil.example/x.png").status_code == 422
        assert ask("data:image/png;base64,AAAA").status_code == 200

    def test_the_engines_own_error_comes_back_as_a_502(self, client, runs):
        base = _with(runs)

        def refuse(request):
            return httpx.Response(400, json={"error": {"message": "context too long"}})

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
        ):
            r = client.post(
                f"{base}/chat", json={"messages": [{"role": "user", "content": "x"}]}
            )
        assert r.status_code == 502 and "context too long" in r.json()["detail"]

    def test_a_slot_is_given_back_after_every_request(self, client, runs):
        base = _with(runs)
        for _ in range(pg.MAX_IN_FLIGHT + 3):
            r = client.post(f"{base}/check")
            assert r.status_code == 200
        from spark_pulse.routers import playground as router

        assert router.slots.count == 0

    def test_past_the_cap_is_a_429(self, client, runs):
        base = _with(runs)
        from spark_pulse.routers import playground as router

        with patch.object(router.slots, "count", pg.MAX_IN_FLIGHT):
            r = client.post(f"{base}/check")
        assert r.status_code == 429 and "wait" in r.json()["detail"]


class TestStopClosesTheEngine:
    def test_closing_the_stream_closes_the_upstream_request(self):
        closed: list[bool] = []

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(1000):
                    yield b"data: {}\n\n"
                    await asyncio.sleep(0.001)

            async def aclose(self):
                closed.append(True)

        def handler(request):
            return httpx.Response(200, stream=Slow())

        async def go():
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            request = client.build_request("POST", "http://engine/v1/chat/completions")
            response = await client.send(request, stream=True)
            up = pg.Upstream(client, response)
            chunks = up.chunks()
            await chunks.__anext__()
            await chunks.aclose()  # the browser went away, or Stop was pressed
            return up

        up = asyncio.run(go())
        assert up.closed and closed == [True]

    def test_the_router_stream_gives_back_its_slot_when_the_reader_stops(
        self, client, runs
    ):
        base = _with(runs)
        from spark_pulse.routers import playground as router

        with client.stream(
            "POST",
            f"{base}/chat",
            json={"messages": [{"role": "user", "content": "x"}]},
        ) as r:
            next(r.iter_bytes())
        assert router.slots.count == 0


class TestKinds:
    def test_embeddings_give_dimensions_and_a_similarity_for_two(self, client, runs):
        base = _with(runs, "embedding")
        one = client.post(f"{base}/embeddings", json={"texts": ["a cat"]}).json()
        two = client.post(
            f"{base}/embeddings", json={"texts": ["a cat", "a cat"]}
        ).json()
        assert one["dimensions"] == 384 and one["similarity"] is None
        assert two["similarity"] == pytest.approx(1.0)
        assert (
            client.post(
                f"{base}/embeddings", json={"texts": ["a", "b", "c"]}
            ).status_code
            == 422
        )

    def test_decision_returns_bars_that_sum_to_one(self, client, runs):
        base = _with(runs, "decision")
        r = client.post(
            f"{base}/decision",
            json={
                "state": "A late parcel.",
                "questions": [
                    {
                        "type": "choice",
                        "text": "Which team?",
                        "options": ["billing", "delivery"],
                    },
                    {"type": "yes_no", "text": "Wants a refund."},
                ],
            },
        ).json()
        choice, yes = r["answers"]
        assert sum(b["probability"] for b in choice["bars"]) == pytest.approx(1.0)
        assert yes["bars"][0]["probability"] == pytest.approx(0.82)

    def test_a_choice_with_one_option_is_refused(self, client, runs):
        base = _with(runs, "decision")
        r = client.post(
            f"{base}/decision",
            json={
                "state": "x",
                "questions": [{"type": "choice", "text": "q", "options": ["a"]}],
            },
        )
        assert r.status_code == 422

    def test_an_image_is_decodable_and_a_huge_size_is_refused(self, client, runs):
        base = _with(runs, "image")
        r = client.post(
            f"{base}/image", json={"prompt": "a dog", "size": "256x256", "seed": 4}
        ).json()
        assert r["decodable"] and r["mime"] == "image/png"
        assert base64.b64decode(r["image_base64"])[:4] == b"\x89PNG"
        assert (
            client.post(
                f"{base}/image", json={"prompt": "x", "size": "9000x9000"}
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"{base}/image", json={"prompt": "x", "size": "a/b"}
            ).status_code
            == 422
        )

    def _sent(self, monkeypatch):
        """What reaches the engine, in order: (path, body)."""
        seen: list[tuple[str, dict]] = []
        handle = playground_engine._handle

        async def spy(request):
            seen.append((request.url.path, json.loads(request.content or b"{}")))
            return await handle(request)

        monkeypatch.setattr(playground_engine, "_handle", spy)
        return seen

    def test_a_lora_taken_in_the_request_is_added_to_it(
        self, client, runs, monkeypatch
    ):
        lora = {"name": "ink", "trigger": "ink wash", "scale": 0.8}
        base = _with(runs, "image", engine="vllm-omni", loras=[lora])
        listed = client.get("/api/playground/runs").json()[0]
        assert listed["loras"] == [lora]

        seen = self._sent(monkeypatch)
        r = client.post(f"{base}/image", json={"prompt": "a dog", "lora": "ink"})
        assert r.json()["lora"] == "ink"
        assert [path for path, _ in seen] == ["/v1/images/generations"]
        assert seen[0][1]["lora"] == {"name": "ink", "path": "/loras/ink", "scale": 0.8}
        # Without one the request is the request it always was.
        client.post(f"{base}/image", json={"prompt": "a dog"})
        assert "lora" not in seen[1][1]

        r = client.post(f"{base}/image", json={"prompt": "a dog", "lora": "nope"})
        assert r.status_code == 400 and "no LoRA named nope" in r.json()["detail"]

    def test_a_lora_set_by_a_call_is_set_before_the_picture_and_ended_for_a_plain_one(
        self, client, runs, monkeypatch
    ):
        lora = {"name": "ink", "trigger": "", "scale": 1.0}
        base = _with(runs, "image", engine="sglang-diffusion", loras=[lora])
        seen = self._sent(monkeypatch)

        client.post(f"{base}/image", json={"prompt": "a dog", "lora": "ink"})
        client.post(f"{base}/image", json={"prompt": "a dog"})
        assert [path for path, _ in seen] == [
            "/v1/set_lora",
            "/v1/images/generations",
            "/v1/unmerge_lora_weights",
            "/v1/images/generations",
        ]
        assert seen[0][1] == {
            "lora_nickname": "ink",
            "lora_path": "/loras/ink/adapter_model.safetensors",
            "strength": 1.0,
        }
        assert "lora" not in seen[1][1]

    def test_speech_lists_voices_and_answers_audible_sound(self, client, runs):
        base = _with(runs, "speech")
        assert client.get(f"{base}/voices").json()["voices"][0] == "alloy"
        r = client.post(
            f"{base}/speech", json={"text": "hello", "voice": "alloy"}
        ).json()
        assert (
            r["decodable"]
            and not r["silent"]
            and r["audio_seconds"] == pytest.approx(1.5)
        )

    def test_transcription_takes_a_file_and_refuses_a_big_one(self, client, runs):
        base = _with(runs, "transcription")
        r = client.post(
            f"{base}/transcription",
            files={"file": ("a.wav", b"RIFF", "audio/wav")},
            data={"language": "en"},
        )
        assert r.status_code == 200 and r.json()["text"]
        with patch.object(pg, "MAX_UPLOAD_BYTES", 10):
            big = client.post(
                f"{base}/transcription",
                files={"file": ("a.wav", b"x" * 50, "audio/wav")},
            )
        assert big.status_code == 413


class TestCheck:
    @pytest.mark.parametrize(
        "kind", ["chat", "embedding", "decision", "image", "speech", "transcription"]
    )
    def test_every_kind_works_against_the_simulated_engine(self, client, runs, kind):
        base = _with(runs, kind)
        r = client.post(f"{base}/check").json()
        assert r["kind"] == kind and r["verdict"] == "works", r
        assert r["total_seconds"] is not None
        if kind == "chat":
            assert r["first_token_seconds"] is not None and r["tokens"]
        else:
            # Unknown is never zero.
            assert r["first_token_seconds"] is None

    def test_an_engine_error_is_failed_with_its_words(self, client, runs):
        base = _with(runs)

        def refuse(request):
            return httpx.Response(
                500, json={"error": {"message": "CUDA out of memory"}}
            )

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
        ):
            r = client.post(f"{base}/check").json()
        assert r["verdict"] == "failed" and "CUDA out of memory" in r["error"]
        assert r["tokens"] is None and r["total_seconds"] is None

    @pytest.mark.parametrize(
        "kind,handler,reason",
        [
            (
                "embedding",
                lambda p: {"data": [{"embedding": [0.0] * 8}]},
                "zero_vector",
            ),
            (
                "embedding",
                lambda p: {"data": [{"embedding": [float("nan")] * 8}]},
                "bad_vector",
            ),
        ],
    )
    def test_an_answer_that_looks_wrong_says_why(
        self, client, runs, kind, handler, reason
    ):
        base = _with(runs, kind)

        def odd(request):
            return httpx.Response(
                200,
                content=__import__("json")
                .dumps(handler(None))
                .replace("NaN", "NaN")
                .encode(),
            )

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(odd)),
        ):
            r = client.post(f"{base}/check").json()
        assert r["verdict"] == "looks_wrong" and r["reason"] == reason

    def test_silent_audio_a_broken_picture_and_empty_text_look_wrong(
        self, client, runs
    ):
        silent = playground_engine._wav()
        silent = silent[:44] + bytes(len(silent) - 44)
        cases = {
            "speech": (
                lambda r: (
                    httpx.Response(200, json={"voices": []})
                    if r.url.path.endswith("voices")
                    else httpx.Response(200, content=silent)
                ),
                "silent_audio",
            ),
            "image": (
                lambda r: httpx.Response(
                    200,
                    json={
                        "data": [
                            {"b64_json": base64.b64encode(b"not a picture").decode()}
                        ]
                    },
                ),
                "bad_picture",
            ),
            "transcription": (
                lambda r: httpx.Response(200, json={"text": "  "}),
                "empty_text",
            ),
        }
        for kind, (handler, reason) in cases.items():
            base = _with(runs, kind)
            with patch.object(
                pg,
                "_client",
                lambda t, h=handler: httpx.AsyncClient(
                    transport=httpx.MockTransport(h)
                ),
            ):
                r = client.post(f"{base}/check").json()
            assert (r["verdict"], r["reason"]) == ("looks_wrong", reason), kind


class TestNothingIsKept:
    def test_the_prompt_and_the_answer_reach_no_log_and_no_event(
        self, client, runs, caplog
    ):
        base = _with(runs)
        secret = "needle-in-the-prompt-7731"
        with caplog.at_level("DEBUG"):
            with client.stream(
                "POST",
                f"{base}/chat",
                json={"messages": [{"role": "user", "content": secret}]},
            ) as r:
                "".join(r.iter_text())
        assert secret not in caplog.text


class TestTheEngineIsReachedOnlyThroughTheServer:
    def test_no_key_is_sent_and_a_401_says_the_run_asks_for_one(self, client, runs):
        base = _with(runs, "embedding", env={"VLLM_API_KEY": "[REDACTED]"})
        seen: list[dict] = []

        def spy(request):
            seen.append(dict(request.headers))
            return httpx.Response(401, json={"error": "bad key"})

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(spy)),
        ):
            r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert "authorization" not in seen[0]
        assert seen[0]["accept-encoding"] == "identity"
        assert r.status_code == 502 and "asks for an API key" in r.json()["detail"]

    def test_the_url_is_the_runs_own_and_the_path_is_fixed(self, client, runs):
        base = _with(runs, "embedding", port=8123)
        urls: list[str] = []

        def spy(request):
            urls.append(str(request.url))
            return httpx.Response(200, json={"data": [{"embedding": [1.0]}]})

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(spy)),
        ):
            client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert urls == ["http://127.0.0.1:8123/v1/embeddings"] or urls[0].endswith(
            ":8123/v1/embeddings"
        )

    def test_a_redirect_is_not_followed(self, client, runs):
        base = _with(runs, "embedding")
        hits: list[str] = []

        def redirect(request):
            hits.append(request.url.host)
            return httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest"}
            )

        def make(t):
            return httpx.AsyncClient(
                transport=httpx.MockTransport(redirect), follow_redirects=False
            )

        with patch.object(pg, "_client", make):
            r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert r.status_code == 502 and len(hits) == 1

    def test_the_real_client_follows_no_redirect(self):
        assert pg._client(5.0).follow_redirects is False

    def test_the_runs_picker_lists_nothing_while_the_feature_is_off(self, client, runs):
        with patch.object(
            type(config),
            "playground_enabled",
            new_callable=PropertyMock,
            return_value=False,
        ):
            assert client.get("/api/playground/runs").status_code == 409


def _engine(handler):
    return patch.object(
        pg,
        "_client",
        lambda t: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


class TestSlots:
    def test_a_finished_stream_gives_its_slot_back_once_among_others_in_flight(
        self, client, runs
    ):
        from spark_pulse.routers import playground as router

        base = _with(runs)
        held = [router.slots.take() for _ in range(3)]
        try:
            with client.stream(
                "POST",
                f"{base}/chat",
                json={"messages": [{"role": "user", "content": "x"}]},
            ) as r:
                "".join(r.iter_text())
            assert router.slots.count == 3
            client.post(f"{base}/check")
            assert router.slots.count == 3
        finally:
            for slot in held:
                slot.release()
        assert router.slots.count == 0

    def test_a_slot_is_released_exactly_once(self):
        from spark_pulse.routers import playground as router

        slot = router.slots.take()
        other = router.slots.take()
        slot.release()
        slot.release()
        assert router.slots.count == 1
        other.release()


class TestBoundedAnswers:
    def test_an_encoded_answer_is_refused(self, client, runs):
        base = _with(runs, "embedding")

        def zipped(request):
            return httpx.Response(
                200, content=b"x", headers={"content-encoding": "gzip"}
            )

        with _engine(zipped):
            r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert r.status_code == 502 and "encoded" in r.json()["detail"]

    def test_an_answer_past_its_cap_is_refused_while_reading(self, client, runs):
        base = _with(runs, "embedding")

        class Endless(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(10_000):
                    yield b"x" * 1024

        with _engine(lambda r: httpx.Response(200, stream=Endless())):
            with patch.dict(pg.CAPS, {"json": 4096}):
                r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert r.status_code == 502 and "larger than" in r.json()["detail"]

    def test_a_stream_past_its_limit_ends_with_an_error_event(self, client, runs):
        base = _with(runs)
        with patch.object(pg, "MAX_STREAM_BYTES", 2000):
            with client.stream(
                "POST",
                f"{base}/chat",
                json={"messages": [{"role": "user", "content": "x"}]},
            ) as r:
                text = "".join(r.iter_text())
        assert "ran past its limit" in text

    def test_a_check_does_not_parse_the_buffer_again(self):
        reader = pg.SseReader()
        events = []
        for _ in range(500):
            events += reader.feed(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
        assert len(events) == 500 and reader._buffer == b""
        assert reader.flush() == []
        tail = pg.SseReader()
        assert tail.feed(b'data: {"x": 1}') == []
        assert tail.flush() == [{"x": 1}]


class TestRequestBounds:
    def test_a_body_past_the_limit_is_refused_before_it_is_read(self, client, runs):
        base = _with(runs, "embedding")
        r = client.post(
            f"{base}/embeddings",
            content=b"x" * 300_000,
            headers={"content-type": "application/json"},
        )
        assert r.status_code == 413

    def test_a_body_with_no_declared_length_is_counted_as_it_comes(self, client, runs):
        base = _with(runs, "embedding")

        def chunks():
            for _ in range(100):
                yield b"x" * 10_000

        r = client.post(
            f"{base}/embeddings",
            content=chunks(),
            headers={"content-type": "application/json"},
        )
        assert r.status_code == 413

    def test_an_upload_is_refused_by_size_before_it_is_spooled(self, client, runs):
        base = _with(runs, "transcription")
        r = client.post(
            f"{base}/transcription",
            files={"file": ("a.wav", b"x" * (27 * 1024 * 1024), "audio/wav")},
        )
        assert r.status_code == 413

    @pytest.mark.parametrize(
        "messages",
        [
            [{"role": "user", "content": "x"}] * 101,
            [{"role": "user", "content": [{"type": "text", "text": "x"}] * 9}],
            [{"role": "user", "content": "x" * 90_000}] * 4,
            [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,AA"},
                        }
                    ]
                    * 5,
                }
            ],
        ],
    )
    def test_counts_and_totals_are_bounded(self, client, runs, messages):
        base = _with(runs)
        assert (
            client.post(f"{base}/chat", json={"messages": messages}).status_code == 422
        )

    def test_a_bad_port_is_a_clear_refusal(self, client, runs):
        base = _with(runs, port="http")
        r = client.post(f"{base}/check")
        assert r.status_code == 409 and "port" in r.json()["detail"]
        base = _with(runs, port=70000)
        assert client.post(f"{base}/check").status_code == 409


class TestVerdicts:
    def test_a_model_that_only_thought_works_and_says_so(self, client, runs):
        base = _with(runs)

        def thinking(request):
            body = b'data: {"choices":[{"delta":{"reasoning_content":"hmm"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=body)

        with _engine(thinking):
            r = client.post(f"{base}/check").json()
        assert (r["verdict"], r["note"]) == ("works", "only_thought")

    def test_an_error_event_in_a_stream_is_a_failure_with_the_engines_words(
        self, client, runs
    ):
        base = _with(runs)

        def broken(request):
            body = b'data: {"choices":[{"delta":{"content":"a"}}]}\n\ndata: {"error":{"message":"CUDA error --api-key abc123"}}\n\n'
            return httpx.Response(200, content=body)

        with _engine(broken):
            r = client.post(f"{base}/check").json()
        assert r["verdict"] == "failed" and "CUDA error" in r["error"]
        assert "abc123" not in r["error"]

    def test_a_stream_that_ends_without_its_marker_is_noted_as_cut_short(
        self, client, runs
    ):
        base = _with(runs)

        def cut(request):
            return httpx.Response(
                200, content=b'data: {"choices":[{"delta":{"content":"hi"}}]}'
            )

        with _engine(cut):
            r = client.post(f"{base}/check").json()
        assert (r["verdict"], r["note"]) == ("works", "cut_short")

    def test_an_engine_that_refuses_the_streaming_fields_is_asked_once_without_them(
        self, client, runs
    ):
        base = _with(runs)
        bodies: list[dict] = []

        def picky(request):
            import json as _json

            body = _json.loads(request.content)
            bodies.append(body)
            if "stream_options" in body:
                return httpx.Response(
                    400, json={"error": {"message": "unknown field stream_options"}}
                )
            return httpx.Response(
                200,
                content=b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )

        with _engine(picky):
            r = client.post(f"{base}/check").json()
        assert r["verdict"] == "works" and len(bodies) == 2
        assert (
            "stream_options" not in bodies[1]
            and "chat_template_kwargs" not in bodies[1]
        )

    def test_the_second_refusal_is_the_one_reported(self, client, runs):
        base = _with(runs)

        def always(request):
            return httpx.Response(400, json={"error": {"message": "context too long"}})

        with _engine(always):
            r = client.post(
                f"{base}/chat", json={"messages": [{"role": "user", "content": "x"}]}
            )
        assert r.status_code == 502 and "context too long" in r.json()["detail"]

    def test_a_cloning_only_speech_model_is_given_a_voice_to_copy(self, client, runs):
        base = _with(runs, "speech")
        bodies: list[dict] = []
        good = playground_engine._wav()

        def cloner(request):
            if request.url.path.endswith("voices"):
                return httpx.Response(200, json=[])
            import json as _json

            body = _json.loads(request.content)
            bodies.append(body)
            if "ref_audio" not in body:
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Base checkpoint does not support task_type='CustomVoice'"
                        }
                    },
                )
            return httpx.Response(200, content=good)

        with _engine(cloner):
            r = client.post(f"{base}/check").json()
            assert (r["verdict"], r["note"]) == ("works", "cloned_sample")
            own = client.post(
                f"{base}/speech",
                json={
                    "text": "hi",
                    "ref_audio": "data:audio/wav;base64,AAAA",
                    "ref_text": "hello",
                },
            ).json()
            sample = client.post(
                f"{base}/speech", json={"text": "hi", "sample": True}
            ).json()
        assert own["decodable"] and sample["decodable"]
        assert bodies[1]["task_type"] == "Base" and bodies[2]["ref_text"] == "hello"
        assert bodies[3]["ref_audio"].startswith("data:audio/wav")

    def test_what_came_back_is_told_beside_the_time(self, client, runs):
        for kind, key in (
            ("embedding", "dimensions"),
            ("image", "width"),
            ("speech", "audio_seconds"),
            ("decision", "answers"),
            ("transcription", "words"),
            ("chat", "characters"),
        ):
            base = _with(runs, kind)
            r = client.post(f"{base}/check").json()
            assert key in r["came_back"], (kind, r)

    @pytest.mark.parametrize(
        "data",
        [
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,  # a header and nothing else
            playground_engine._png(8, 8, 0)[:-20],  # cut short
            b"\xff\xd8\xff\xe0",  # a JPEG start
            b"RIFF\x00\x00\x00\x00WEBP",
        ],
    )
    def test_a_partial_or_empty_picture_is_not_a_picture(self, data):
        assert pg.image_facts(data) is None

    def test_a_whole_picture_and_a_zero_sized_one(self):
        whole = playground_engine._png(8, 6, 0)
        assert pg.image_facts(whole) == {"mime": "image/png", "width": 8, "height": 6}
        zero = whole[:16] + b"\x00\x00\x00\x00" + whole[20:]
        assert pg.image_facts(zero) is None


class TestHonestyAboutErrors:
    def test_the_engines_error_text_is_scrubbed(self, client, runs):
        base = _with(runs, "embedding")

        def leaky(request):
            return httpx.Response(
                500, json={"error": {"message": "boot failed: --api-key sk-leak-9"}}
            )

        with _engine(leaky):
            r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert "sk-leak-9" not in r.text

    def test_resolve_runs_off_the_event_loop(self, client, runs):
        import threading

        base = _with(runs)
        seen: list[bool] = []
        original = pg.resolve

        def spy(*a, **k):
            seen.append(threading.current_thread() is threading.main_thread())
            return original(*a, **k)

        with patch.object(pg, "resolve", spy):
            client.post(f"{base}/check")
        assert seen == [False]


class TestLeaving:
    """The browser goes, through the real middleware stack: the engine's request
    is closed in every phase and kind."""

    @staticmethod
    def _serve(runs):
        import socket
        import threading
        import time as _time

        import uvicorn

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = uvicorn.Server(
            uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_level="error")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            _time.sleep(0.05)
        return server, thread, port

    @pytest.mark.parametrize(
        "path,body",
        [
            ("check", None),
            ("embeddings", {"texts": ["a"]}),
            ("chat", {"messages": [{"role": "user", "content": "x"}]}),
        ],
    )
    def test_leaving_while_the_engine_has_not_answered_closes_its_request(
        self, runs, path, body
    ):
        import socket
        import threading

        kind = {"check": "embedding", "embeddings": "embedding", "chat": "chat"}[path]
        base = _with(runs, kind)
        closed = threading.Event()
        started = threading.Event()

        class Hang(httpx.AsyncByteStream):
            async def __aiter__(self):
                started.set()
                await asyncio.sleep(30)
                yield b""

            async def aclose(self):
                closed.set()

        async def handler(request):
            started.set()
            try:
                await asyncio.sleep(30)  # headers never come
            except asyncio.CancelledError:
                closed.set()
                raise

        server, thread, port = self._serve(runs)
        try:
            with patch.object(
                pg,
                "_client",
                lambda t: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            ):
                import json as _json

                payload = _json.dumps(body or {}).encode()
                sock = socket.create_connection(("127.0.0.1", port))
                sock.sendall(
                    (
                        f"POST {base}/{path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
                    ).encode()
                    + payload
                )
                assert started.wait(5), "the engine was never asked"
                sock.close()  # the browser leaves
                assert closed.wait(5), "the engine's request was not closed"
        finally:
            server.should_exit = True
            thread.join(5)

    def test_leaving_mid_stream_closes_the_engine_request_and_frees_the_slot(
        self, runs
    ):
        import socket
        import threading

        from spark_pulse.routers import playground as router

        base = _with(runs)
        closed = threading.Event()
        flowing = threading.Event()

        class Endless(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    flowing.set()
                    yield b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
                    await asyncio.sleep(0.02)

            async def aclose(self):
                closed.set()

        server, thread, port = self._serve(runs)
        try:
            with patch.object(
                pg,
                "_client",
                lambda t: httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda r: httpx.Response(200, stream=Endless())
                    )
                ),
            ):
                import json as _json

                payload = _json.dumps(
                    {"messages": [{"role": "user", "content": "x"}]}
                ).encode()
                sock = socket.create_connection(("127.0.0.1", port))
                sock.sendall(
                    (
                        f"POST {base}/chat HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n"
                    ).encode()
                    + payload
                )
                assert flowing.wait(5)
                sock.recv(100)
                sock.close()
                assert closed.wait(5)
                import time as _time

                for _ in range(50):
                    if router.slots.count == 0:
                        break
                    _time.sleep(0.05)
                assert router.slots.count == 0
        finally:
            server.should_exit = True
            thread.join(5)


class TestOtherPictureFormats:
    def test_a_whole_jpeg_and_a_webp_are_read_and_cut_ones_are_not(self):
        import struct

        jpeg = (
            b"\xff\xd8\xff\xe0\x00\x04\x00\x00"
            + b"\xff\xc0\x00\x11\x08"
            + struct.pack(">HH", 20, 30)
            + b"\x03"
            + b"\x00" * 9
            + b"\xff\xd9"
        )
        assert pg.image_facts(jpeg) == {"mime": "image/jpeg", "width": 30, "height": 20}
        assert pg.image_facts(jpeg[:-2]) is None
        assert pg.image_facts(b"\xff\xd8\xff\xe0\x00\x04\x00\x00\xff\xd9") is None
        x = (
            b"VP8X"
            + b"\x0a\x00\x00\x00"
            + b"\x00" * 4
            + (63).to_bytes(3, "little")
            + (31).to_bytes(3, "little")
        )
        webp = b"RIFF" + (len(x) + 4).to_bytes(4, "little") + b"WEBP" + x
        assert pg.image_facts(webp) == {"mime": "image/webp", "width": 64, "height": 32}
        assert pg.image_facts(webp + b"x") is None
        lossless = (
            b"VP8L"
            + b"\x05\x00\x00\x00"
            + b"\x2f"
            + (99 | (49 << 14)).to_bytes(4, "little")
            + b"\x00" * 6
        )
        webp = b"RIFF" + (len(lossless) + 4).to_bytes(4, "little") + b"WEBP" + lossless
        assert pg.image_facts(webp)["width"] == 100
        assert pg.image_facts(b"GIF89a" + b"\x00" * 40) is None


class TestLastRound:
    def test_a_long_chat_is_not_cut_at_ten_minutes_but_a_check_is_short(self):
        assert pg.CHAT_DEADLINE_SECONDS == 3600 and pg.CHECK_DEADLINE_SECONDS <= 180
        assert pg.TIMEOUTS["chat"] == 600  # the per-read timeout stays

    def test_a_chat_past_its_deadline_ends_with_an_error_event(self, client, runs):
        base = _with(runs)
        with patch.object(pg, "CHAT_DEADLINE_SECONDS", 0.0):
            with client.stream(
                "POST",
                f"{base}/chat",
                json={"messages": [{"role": "user", "content": "x"}]},
            ) as r:
                text = "".join(r.iter_text())
        assert "ran past its limit" in text

    def test_a_stream_that_breaks_mid_line_still_shows_the_error(self):
        event = pg._error_event("the engine's stream broke")
        assert event.startswith(b"\n\n")
        reader = pg.SseReader()
        events = reader.feed(b'data: {"choices":[{"delta":{"con') + reader.feed(event)
        assert [pg.event_error(e) for e in events] == ["the engine's stream broke"]

    def test_padding_after_valid_json_never_starts_engine_work(self, client, runs):
        base = _with(runs, "embedding")
        calls: list[int] = []

        def engine(request):
            calls.append(1)
            return httpx.Response(200, json={"data": []})

        body = b'{"texts": ["a"]}' + b" " * 300_000
        with _engine(engine):
            r = client.post(
                f"{base}/embeddings",
                content=(body[i : i + 50_000] for i in range(0, len(body), 50_000)),
                headers={"content-type": "application/json"},
            )
        assert r.status_code == 413 and calls == []
