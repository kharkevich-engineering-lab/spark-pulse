"""``spark-pulse mcp``: the stdio bridge to a control plane's ``/mcp``.

The bridge is the Streamable HTTP *client*: it mirrors the version, method
and name into the headers the endpoint checks, relays a stream as it arrives,
signs in with OAuth when the control plane asks, turns an unreachable control
plane into a JSON-RPC error the assistant can show, and cancels an in-flight
request when stdin says so.

The end-to-end tests point it at the real app over ASGI, so what the bridge
sends is what the endpoint accepts — not what a fake of the endpoint does.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from spark_pulse import mcp_server, oauth, sessions
from spark_pulse.app import create_app
from spark_pulse.mcp_server import OAuth, Bridge, TokenStore, endpoint_for, serve

MODERN = "2026-07-28"


def _meta():
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def mock_bridge(handler):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Bridge("http://cp/mcp", client)


async def collect(bridge, message) -> list:
    return [reply async for reply in bridge.forward(message)]


class _Held:
    """An OAuth stand-in holding one token."""

    def __init__(self, token):
        self.access_token = token


class TestEndpoint:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("http://spark-01:8100", "http://spark-01:8100/mcp"),
            ("http://spark-01:8100/", "http://spark-01:8100/mcp"),
            ("http://spark-01:8100/custom", "http://spark-01:8100/custom"),
        ],
    )
    def test_a_root_gets_the_mcp_path(self, url, expected):
        assert endpoint_for(url) == expected


class TestHeaders:
    def test_a_modern_request_mirrors_its_version_method_and_name(self):
        bridge = Bridge("http://cp/mcp", None, _Held("tok"))
        headers = bridge.headers_for(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_recipes", "_meta": _meta()},
            }
        )
        assert headers["MCP-Protocol-Version"] == MODERN
        assert headers["Mcp-Method"] == "tools/call"
        assert headers["Mcp-Name"] == "list_recipes"
        assert headers["Authorization"] == "Bearer tok"
        assert "text/event-stream" in headers["Accept"]

    def test_a_task_request_names_its_task(self):
        headers = Bridge("u", None).headers_for(
            {"method": "tasks/get", "params": {"taskId": "abc"}}
        )
        assert headers["Mcp-Name"] == "abc"
        assert "Authorization" not in headers

    @pytest.mark.parametrize("value", ["naïve", " padded", "=?base64?x?="])
    def test_an_unsafe_name_is_base64_wrapped(self, value):
        headers = Bridge("u", None).headers_for(
            {"method": "resources/read", "params": {"uri": value}}
        )
        wrapped = headers["Mcp-Name"]
        assert wrapped.startswith("=?base64?") and wrapped.endswith("?=")
        assert base64.b64decode(wrapped[9:-2]).decode() == value

    def test_a_legacy_client_carries_the_negotiated_version(self):
        bridge = Bridge("u", None)
        assert "MCP-Protocol-Version" not in bridge.headers_for(
            {"method": "tools/list"}
        )
        bridge.legacy_version = "2025-06-18"
        assert bridge.headers_for({"method": "tools/list"})["MCP-Protocol-Version"] == (
            "2025-06-18"
        )
        assert "MCP-Protocol-Version" not in bridge.headers_for(
            {"method": "initialize"}
        )


class TestForward:
    async def test_a_notification_gets_nothing_back(self):
        bridge = mock_bridge(lambda request: httpx.Response(202))
        assert await collect(bridge, {"jsonrpc": "2.0", "method": "x"}) == []

    async def test_a_json_answer_is_returned(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {}}
        bridge = mock_bridge(lambda request: httpx.Response(200, json=reply))
        assert await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "ping"}) == [
            reply
        ]

    async def test_a_batch_answer_is_every_reply(self):
        replies = [{"jsonrpc": "2.0", "id": 1, "result": {}}]
        bridge = mock_bridge(lambda request: httpx.Response(200, json=replies))
        assert await collect(bridge, [{"jsonrpc": "2.0", "id": 1}]) == replies

    async def test_an_event_stream_is_unpacked(self):
        body = (
            'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            ": keep-alive\n\n"
            'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'
        )
        bridge = mock_bridge(
            lambda request: httpx.Response(
                200, text=body, headers={"content-type": "text/event-stream"}
            )
        )
        replies = await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "x"})
        assert [r.get("id") for r in replies] == [None, 1]

    async def test_an_initialize_answer_sets_the_legacy_version(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
        bridge = mock_bridge(lambda request: httpx.Response(200, json=reply))
        await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert bridge.legacy_version == "2025-06-18"

    async def test_a_401_without_oauth_says_sign_in_did_not_complete(self):
        bridge = mock_bridge(
            lambda request: httpx.Response(401, json={"detail": "Not authenticated"})
        )
        [reply] = await collect(bridge, {"jsonrpc": "2.0", "id": 4, "method": "x"})
        assert reply["id"] == 4
        assert "Sign-in did not complete" in reply["error"]["message"]

    async def test_an_error_without_an_id_gets_the_requests(self):
        """The endpoint refuses a bad token before reading the body, so its
        error carries no id — which a client cannot match to anything."""
        refusal = {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Unauthorized"},
        }
        bridge = mock_bridge(lambda request: httpx.Response(401, json=refusal))
        [reply] = await collect(bridge, {"jsonrpc": "2.0", "id": 5, "method": "x"})
        assert reply["id"] == 5
        assert reply["error"]["message"] == "Unauthorized"

    async def test_a_non_json_answer_to_a_notification_is_dropped(self):
        bridge = mock_bridge(lambda request: httpx.Response(500, text="oops"))
        assert await collect(bridge, {"jsonrpc": "2.0", "method": "x"}) == []
        [reply] = await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "x"})
        assert "500" in reply["error"]["message"]

    async def test_an_unreachable_control_plane_is_an_error_not_a_crash(self):
        def refuse(request):
            raise httpx.ConnectError("refused")

        bridge = mock_bridge(refuse)
        [reply] = await collect(bridge, {"jsonrpc": "2.0", "id": 2, "method": "x"})
        assert "cannot reach Spark Pulse" in reply["error"]["message"]
        assert await collect(bridge, {"jsonrpc": "2.0", "method": "x"}) == []


def _lines(*messages, gate: asyncio.Event | None = None):
    queue = [
        (m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n"
        for m in messages
    ]

    async def read_line() -> bytes:
        if queue:
            return queue.pop(0)
        if gate is not None:
            await gate.wait()
        return b""

    return read_line


class TestServe:
    async def test_lines_in_answers_out_and_garbage_is_a_parse_error(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {}}
        bridge = mock_bridge(lambda request: httpx.Response(200, json=reply))
        written: list = []
        await serve(
            bridge,
            _lines({"jsonrpc": "2.0", "id": 1, "method": "ping"}, b"   ", b"{nope"),
            written.append,
        )
        assert reply in written
        assert any(w.get("error", {}).get("code") == -32700 for w in written)

    async def test_a_cancellation_closes_the_in_flight_request(self):
        started = asyncio.Event()

        async def slow(request):
            started.set()
            await asyncio.sleep(10)
            return httpx.Response(200, json={})

        client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
        bridge = Bridge("http://cp/mcp", client)
        written: list = []
        queue = [
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call"}).encode()
        ]

        async def read_line():
            if queue:
                return queue.pop(0)
            await started.wait()
            if not hasattr(read_line, "cancelled"):
                read_line.cancelled = True
                return json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": 9},
                    }
                ).encode()
            return b""

        await asyncio.wait_for(serve(bridge, read_line, written.append), 2)
        assert written == []


class TestAgainstTheRealEndpoint:
    """The bridge driving the app itself, both eras."""

    @pytest.fixture
    async def bridge(self):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://cp"
        )
        async with client:
            yield Bridge("http://cp/mcp", client)

    async def test_a_modern_tool_call(self, bridge):
        [reply] = await collect(
            bridge,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_recipes", "arguments": {}, "_meta": _meta()},
            },
        )
        assert reply["result"]["resultType"] == "complete"
        assert reply["result"]["isError"] is False

    async def test_a_legacy_session(self, bridge):
        [init] = await collect(
            bridge,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
        )
        assert init["result"]["protocolVersion"] == "2025-06-18"
        assert (
            await collect(
                bridge, {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            == []
        )
        [reply] = await collect(
            bridge,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_settings", "arguments": {}},
            },
        )
        assert isinstance(reply["result"]["structuredContent"], dict)


class TestEntryPoint:
    def test_main_runs_the_bridge_against_the_endpoint(self, monkeypatch, capsys):
        seen: list = []

        async def fake_run(endpoint):
            seen.append(endpoint)

        monkeypatch.setattr(mcp_server, "run", fake_run)
        mcp_server.main("http://spark-01:8100")
        assert seen == ["http://spark-01:8100/mcp"]
        assert "http://spark-01:8100/mcp" in capsys.readouterr().err

    def test_an_interrupt_exits_quietly(self, monkeypatch):
        def interrupted(coro):
            coro.close()
            raise KeyboardInterrupt

        monkeypatch.setattr(mcp_server.asyncio, "run", interrupted)
        mcp_server.main("http://x")

    async def test_run_wires_stdin_and_stdout(self, monkeypatch, capsys, tmp_path):
        import io
        import sys

        stdin = io.BytesIO(b"")
        monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": stdin})())
        await mcp_server.run("http://127.0.0.1:1/mcp", TokenStore(tmp_path / "t.json"))
        assert capsys.readouterr().out == ""

    async def test_run_writes_one_line_per_answer(self, monkeypatch, capsys, tmp_path):
        import io
        import sys

        stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": stdin})())
        await mcp_server.run("http://127.0.0.1:1/mcp", TokenStore(tmp_path / "t.json"))
        line = capsys.readouterr().out.strip()
        assert json.loads(line)["id"] == 1


class TestStreaming:
    async def test_each_message_is_relayed_as_it_arrives(self):
        """A listen stream never ends on its own: the bridge must write each
        message when it comes, not when the response closes."""
        release = asyncio.Event()

        async def body():
            yield b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
            await release.wait()
            yield b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n'

        bridge = mock_bridge(
            lambda request: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            )
        )
        replies = bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "x"})
        first = await asyncio.wait_for(replies.__anext__(), 1)
        assert first["method"] == "notifications/progress"
        release.set()
        second = await asyncio.wait_for(replies.__anext__(), 1)
        assert second["id"] == 1

    async def test_a_last_event_without_a_blank_line_still_counts(self):
        bridge = mock_bridge(
            lambda request: httpx.Response(
                200,
                text='data: {"jsonrpc":"2.0","id":1,"result":{}}',
                headers={"content-type": "text/event-stream"},
            )
        )
        assert await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "x"}) == [
            {"jsonrpc": "2.0", "id": 1, "result": {}}
        ]

    async def test_junk_on_a_stream_is_skipped(self):
        bridge = mock_bridge(
            lambda request: httpx.Response(
                200,
                text="data: {nope\n\ndata: [1]\n\ndata: {nope",
                headers={"content-type": "text/event-stream"},
            )
        )
        assert await collect(bridge, {"jsonrpc": "2.0", "id": 1, "method": "x"}) == []

    async def test_end_of_input_closes_an_open_stream(self):
        """A listen stream outlives every request; stdin closing ends it."""
        opened = asyncio.Event()

        async def body():
            opened.set()
            yield b'data: {"jsonrpc":"2.0","method":"notifications/x"}\n\n'
            await asyncio.sleep(30)

        bridge = mock_bridge(
            lambda request: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            )
        )
        sent = False

        async def read_line():
            nonlocal sent
            if not sent:
                sent = True
                return json.dumps(
                    {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen"}
                ).encode()
            await opened.wait()
            await asyncio.sleep(0.05)
            return b""

        written: list = []
        await asyncio.wait_for(serve(bridge, read_line, written.append), 2)
        assert written[0]["method"] == "notifications/x"


class TestTokenStore:
    def test_it_keeps_one_entry_per_endpoint_at_0600(self, tmp_path):
        import os
        import stat

        store = TokenStore(tmp_path / "nested" / "bridge.json")
        assert store.load("http://a/mcp") == {}
        store.save("http://a/mcp", {"access_token": "1"})
        store.save("http://b/mcp", {"access_token": "2"})
        assert store.load("http://a/mcp") == {"access_token": "1"}
        mode = stat.S_IMODE(os.stat(store.path).st_mode)
        assert mode == 0o600

    def test_an_unreadable_file_is_empty(self, tmp_path):
        path = tmp_path / "bridge.json"
        path.write_text("not json")
        assert TokenStore(path).load("x") == {}
        path.write_text("[1]")
        assert TokenStore(path).load("x") == {}
        path.write_text('{"x": 3}')
        assert TokenStore(path).load("x") == {}

    def test_the_default_path_is_under_the_config_directory(self):
        assert mcp_server.default_store_path().parts[-3:] == (
            ".config",
            "spark-pulse",
            "mcp-bridge.json",
        )


# ── OAuth against the real app ───────────────────────────────────────────────

TOOLS_CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "list_recipes", "arguments": {}, "_meta": _meta()},
}


@pytest.fixture
async def guarded(monkeypatch):
    """The app with sign-in on, an ASGI client for the bridge and one for the
    operator's browser (signed in)."""
    oauth._pending.clear()
    app = create_app()
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    transport = httpx.ASGITransport(app=app)
    bridge_client = httpx.AsyncClient(transport=transport, base_url="http://cp")
    browser = httpx.AsyncClient(transport=transport, base_url="http://cp")
    browser.cookies.set(
        "token",
        sessions.create(expires_at=9e9, user={"sub": "op-1", "email": "op@x.test"}),
    )
    async with bridge_client, browser:
        yield bridge_client, browser


def operator(browser, decision="allow", seen=None):
    """A browser that signs in when the bridge opens one: it approves the
    consent page and follows the redirect to the bridge's loopback port."""
    tasks: list = []

    async def browse(url: str) -> None:
        parts = httpx.URL(url)
        page = await browser.get(parts.raw_path.decode())
        request_id = page.text.split('name="request_id" value="')[1].split('"')[0]
        answer = await browser.post(
            "/oauth/authorize", data={"request_id": request_id, "decision": decision}
        )
        location = answer.headers["location"]
        if seen is not None:
            seen.append(location)
        async with httpx.AsyncClient() as real:
            await real.get(location)

    def open_browser(url: str) -> None:
        tasks.append(asyncio.get_running_loop().create_task(browse(url)))

    return open_browser


class TestOAuthSignIn:
    async def test_the_first_call_signs_in_and_the_next_one_does_not(
        self, guarded, tmp_path
    ):
        client, browser = guarded
        opened: list = []
        store = TokenStore(tmp_path / "bridge.json")
        flow = OAuth("http://cp/mcp", client, store, operator(browser, seen=opened))
        bridge = Bridge("http://cp/mcp", client, flow)

        [reply] = await asyncio.wait_for(collect(bridge, TOOLS_CALL), 10)
        assert reply["result"]["isError"] is False
        assert len(opened) == 1
        entry = store.load("http://cp/mcp")
        assert entry["access_token"] and entry["refresh_token"]
        assert entry["resource"] == "http://cp/mcp"

        [again] = await collect(bridge, TOOLS_CALL)
        assert again["result"]["isError"] is False
        assert len(opened) == 1  # no second sign-in

    async def test_an_expired_token_is_refreshed_without_a_browser(
        self, guarded, tmp_path
    ):
        client, browser = guarded
        store = TokenStore(tmp_path / "bridge.json")
        flow = OAuth("http://cp/mcp", client, store, operator(browser))
        bridge = Bridge("http://cp/mcp", client, flow)
        await asyncio.wait_for(collect(bridge, TOOLS_CALL), 10)

        entry = store.load("http://cp/mcp")
        store.save("http://cp/mcp", {**entry, "access_token": "expired"})
        flow.open_browser = lambda url: pytest.fail("refresh should be enough")
        [reply] = await collect(bridge, TOOLS_CALL)
        assert reply["result"]["isError"] is False
        refreshed = store.load("http://cp/mcp")
        assert refreshed["refresh_token"] != entry["refresh_token"]  # rotated

    async def test_a_new_sign_in_registers_afresh(self, guarded, tmp_path):
        """The server forgets a client that holds no live token, so a stored
        client id is never trusted to still exist."""
        client, browser = guarded
        store = TokenStore(tmp_path / "bridge.json")
        flow = OAuth("http://cp/mcp", client, store, operator(browser))
        bridge = Bridge("http://cp/mcp", client, flow)
        await asyncio.wait_for(collect(bridge, TOOLS_CALL), 10)
        client_id = store.load("http://cp/mcp")["client_id"]

        entry = store.load("http://cp/mcp")
        store.save(
            "http://cp/mcp",
            {**entry, "access_token": "gone", "refresh_token": "gone"},
        )
        [reply] = await asyncio.wait_for(collect(bridge, TOOLS_CALL), 10)
        assert reply["result"]["isError"] is False
        assert store.load("http://cp/mcp")["client_id"] != client_id

    async def test_a_denied_consent_is_an_error_the_assistant_can_show(
        self, guarded, tmp_path, capsys
    ):
        client, browser = guarded
        flow = OAuth(
            "http://cp/mcp",
            client,
            TokenStore(tmp_path / "bridge.json"),
            operator(browser, decision="deny"),
        )
        bridge = Bridge("http://cp/mcp", client, flow)
        [reply] = await asyncio.wait_for(collect(bridge, TOOLS_CALL), 10)
        assert "Sign-in did not complete" in reply["error"]["message"]
        assert "sign-in failed" in capsys.readouterr().err

    async def test_nobody_signing_in_times_out(self, guarded, tmp_path, monkeypatch):
        client, _browser = guarded
        monkeypatch.setattr(mcp_server, "LOGIN_SECONDS", 0.1)
        flow = OAuth(
            "http://cp/mcp", client, TokenStore(tmp_path / "b.json"), lambda url: None
        )
        assert await flow.authorize("", None) is False


class TestOAuthRefusals:
    """Each way the server's answers make the bridge stop rather than act."""

    def flow(self, handler, tmp_path):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return OAuth(
            "http://cp/mcp", client, TokenStore(tmp_path / "b.json"), lambda u: None
        )

    def server(self, **overrides):
        document = {
            "issuer": "http://cp",
            "authorization_endpoint": "http://cp/oauth/authorize",
            "token_endpoint": "http://cp/oauth/token",
            "registration_endpoint": "http://cp/oauth/register",
            "code_challenge_methods_supported": ["S256"],
        }
        document.update(overrides)
        return {k: v for k, v in document.items() if v is not None}

    def handler(self, resource=None, server=None, register_status=201):
        def answer(request):
            path = request.url.path
            if path.startswith("/.well-known/oauth-protected-resource"):
                if resource == "404":
                    return httpx.Response(404)
                if resource == "text":
                    return httpx.Response(200, text="hello")
                if resource == "list":
                    return httpx.Response(200, json=[1])
                return httpx.Response(
                    200,
                    json=resource
                    or {
                        "resource": "http://cp/mcp",
                        "authorization_servers": ["http://cp"],
                    },
                )
            if path == "/.well-known/oauth-authorization-server":
                return httpx.Response(200, json=server or self.server())
            if path == "/oauth/register":
                return httpx.Response(register_status, json={"client_id": "c1"})
            return httpx.Response(404)

        return answer

    @pytest.mark.parametrize(
        "kwargs,expected",
        [
            ({"resource": "404"}, "answered 404"),
            ({"resource": "text"}, "is not JSON"),
            ({"resource": "list"}, "not a metadata document"),
            ({"resource": {"resource": "x"}}, "names no authorization server"),
        ],
    )
    async def test_discovery(self, tmp_path, kwargs, expected):
        flow = self.flow(self.handler(**kwargs), tmp_path)
        with pytest.raises(mcp_server.LoginError, match=expected):
            await flow.login("")

    @pytest.mark.parametrize(
        "server,expected",
        [
            ({"issuer": "http://other"}, "issuer does not match"),
            ({"code_challenge_methods_supported": ["plain"]}, "PKCE S256"),
            ({"registration_endpoint": None}, "offers no registration"),
        ],
    )
    async def test_the_authorization_server(self, tmp_path, server, expected):
        flow = self.flow(self.handler(server=self.server(**server)), tmp_path)
        with pytest.raises(mcp_server.LoginError, match=expected):
            await flow.login("")

    async def test_a_refused_registration(self, tmp_path):
        flow = self.flow(self.handler(register_status=400), tmp_path)
        with pytest.raises(mcp_server.LoginError, match="registration answered 400"):
            await flow.login("")

    async def _answered(self, tmp_path, monkeypatch, query, server=None):
        """Run a login whose browser lands on the callback with ``query``."""
        flow = self.flow(self.handler(server=server), tmp_path)

        def browse(url):
            params = dict(httpx.URL(url).params)
            redirect = params["redirect_uri"]

            async def go():
                filled = {
                    k: (params["state"] if v == "STATE" else v)
                    for k, v in query.items()
                }
                async with httpx.AsyncClient() as real:
                    await real.get(redirect, params=filled)

            asyncio.get_running_loop().create_task(go())

        flow.open_browser = browse
        return flow

    async def test_a_state_that_does_not_match(self, tmp_path, monkeypatch):
        flow = await self._answered(tmp_path, monkeypatch, {"code": "c", "state": "x"})
        with pytest.raises(mcp_server.LoginError, match="does not match the request"):
            await asyncio.wait_for(flow.login(""), 5)

    async def test_an_answer_from_another_issuer(self, tmp_path, monkeypatch):
        server = self.server(authorization_response_iss_parameter_supported=True)
        flow = await self._answered(
            tmp_path,
            monkeypatch,
            {"code": "c", "state": "STATE", "iss": "http://evil"},
            server=server,
        )
        with pytest.raises(mcp_server.LoginError, match="another issuer"):
            await asyncio.wait_for(flow.login(""), 5)

    async def test_an_error_answer(self, tmp_path, monkeypatch):
        flow = await self._answered(
            tmp_path, monkeypatch, {"error": "access_denied", "state": "STATE"}
        )
        with pytest.raises(mcp_server.LoginError, match="access_denied"):
            await asyncio.wait_for(flow.login(""), 5)

    async def test_a_refused_code(self, tmp_path, monkeypatch):
        flow = await self._answered(
            tmp_path, monkeypatch, {"code": "c", "state": "STATE"}
        )
        with pytest.raises(mcp_server.LoginError, match="token endpoint answered 404"):
            await asyncio.wait_for(flow.login(""), 5)

    async def test_refresh_needs_what_it_needs(self, tmp_path):
        def unreachable(request):
            raise httpx.ConnectError("down")

        flow = self.flow(unreachable, tmp_path)
        assert await flow.refresh() is False
        flow.store.save(
            "http://cp/mcp",
            {
                "refresh_token": "r",
                "token_endpoint": "http://cp/oauth/token",
                "client_id": "c",
                "resource": "http://cp/mcp",
            },
        )
        assert await flow.refresh() is False

    async def test_another_requests_new_token_is_used_as_is(self, tmp_path):
        flow = self.flow(lambda r: httpx.Response(500), tmp_path)
        flow.store.save("http://cp/mcp", {"access_token": "fresh"})
        assert await flow.authorize("", "stale") is True

    async def test_the_callback_ignores_a_stray_request(self, tmp_path):
        callback = mcp_server._Callback()
        await callback.start()
        try:
            async with httpx.AsyncClient() as real:
                stray = await real.get(f"http://127.0.0.1:{callback.port}/favicon.ico")
                assert "did not complete" in stray.text
                assert not callback.result.done()
                await real.get(f"http://127.0.0.1:{callback.port}/callback?code=x")
            assert callback.result.result() == {"code": "x"}
        finally:
            callback.close()
