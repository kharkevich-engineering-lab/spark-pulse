"""The Playground API, against the simulated engine.

The simulation swaps the transport, so every route here runs the real request
building, bounds and verdicts against an engine that answers like the real ones.
"""

from __future__ import annotations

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
    return TestClient(create_app(), raise_server_exceptions=False)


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

        assert router._in_flight == 0

    def test_past_the_cap_is_a_429(self, client, runs):
        base = _with(runs)
        from spark_pulse.routers import playground as router

        with patch.object(router, "_in_flight", pg.MAX_IN_FLIGHT):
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
        assert router._in_flight == 0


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
    def test_the_engines_key_is_added_here_and_never_comes_back(self, client, runs):
        base = _with(runs, "embedding", env={"VLLM_API_KEY": "sk-secret-1"})
        seen: list[str] = []

        def spy(request):
            seen.append(request.headers.get("authorization", ""))
            return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}]})

        with patch.object(
            pg,
            "_client",
            lambda t: httpx.AsyncClient(transport=httpx.MockTransport(spy)),
        ):
            r = client.post(f"{base}/embeddings", json={"texts": ["a"]})
        assert seen == ["Bearer sk-secret-1"]
        assert "sk-secret-1" not in r.text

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
