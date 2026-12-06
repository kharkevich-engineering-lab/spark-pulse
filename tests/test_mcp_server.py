"""``spark-pulse mcp``: the stdio bridge to a control plane's ``/mcp``.

The bridge is the Streamable HTTP *client*: it mirrors the version, method
and tool name into the headers the endpoint checks, carries the token, turns
an unreachable or unauthorised control plane into a JSON-RPC error the
assistant can show, and cancels an in-flight request when stdin says so.

The end-to-end tests point it at the real app over ASGI, so what the bridge
sends is what the endpoint accepts — not what a fake of the endpoint does.
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from spark_pulse import mcp_server
from spark_pulse.app import create_app
from spark_pulse.mcp_server import Bridge, endpoint_for, serve

MODERN = "2026-07-28"


def _meta():
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def mock_bridge(handler, token=None):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Bridge("http://cp/mcp", token, client)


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
        bridge = Bridge("http://cp/mcp", "tok", None)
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

    @pytest.mark.parametrize("value", ["naïve", " padded", "=?base64?x?="])
    def test_an_unsafe_name_is_base64_wrapped(self, value):
        headers = Bridge("u", None, None).headers_for(
            {"method": "resources/read", "params": {"uri": value}}
        )
        wrapped = headers["Mcp-Name"]
        assert wrapped.startswith("=?base64?") and wrapped.endswith("?=")
        assert base64.b64decode(wrapped[9:-2]).decode() == value

    def test_a_legacy_client_carries_the_negotiated_version(self):
        bridge = Bridge("u", None, None)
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
        assert await bridge.forward({"jsonrpc": "2.0", "method": "x"}) == []

    async def test_a_json_answer_is_returned(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {}}
        bridge = mock_bridge(lambda request: httpx.Response(200, json=reply))
        assert await bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "ping"}) == [
            reply
        ]

    async def test_a_batch_answer_is_every_reply(self):
        replies = [{"jsonrpc": "2.0", "id": 1, "result": {}}]
        bridge = mock_bridge(lambda request: httpx.Response(200, json=replies))
        assert await bridge.forward([{"jsonrpc": "2.0", "id": 1}]) == replies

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
        replies = await bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "x"})
        assert [r.get("id") for r in replies] == [None, 1]

    async def test_an_initialize_answer_sets_the_legacy_version(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18"}}
        bridge = mock_bridge(lambda request: httpx.Response(200, json=reply))
        await bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert bridge.legacy_version == "2025-06-18"

    async def test_a_401_says_which_token_to_set(self):
        bridge = mock_bridge(
            lambda request: httpx.Response(401, json={"detail": "Not authenticated"})
        )
        [reply] = await bridge.forward({"jsonrpc": "2.0", "id": 4, "method": "x"})
        assert reply["id"] == 4
        assert "SPARK_PULSE_MCP_TOKEN" in reply["error"]["message"]

    async def test_an_error_without_an_id_gets_the_requests(self):
        """The endpoint refuses a bad token before reading the body, so its
        error carries no id — which a client cannot match to anything."""
        refusal = {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Unauthorized"},
        }
        bridge = mock_bridge(lambda request: httpx.Response(401, json=refusal))
        [reply] = await bridge.forward({"jsonrpc": "2.0", "id": 5, "method": "x"})
        assert reply["id"] == 5
        assert "SPARK_PULSE_MCP_TOKEN" in reply["error"]["message"]

    async def test_a_non_json_answer_to_a_notification_is_dropped(self):
        bridge = mock_bridge(lambda request: httpx.Response(500, text="oops"))
        assert await bridge.forward({"jsonrpc": "2.0", "method": "x"}) == []
        [reply] = await bridge.forward({"jsonrpc": "2.0", "id": 1, "method": "x"})
        assert "500" in reply["error"]["message"]

    async def test_an_unreachable_control_plane_is_an_error_not_a_crash(self):
        def refuse(request):
            raise httpx.ConnectError("refused")

        bridge = mock_bridge(refuse)
        [reply] = await bridge.forward({"jsonrpc": "2.0", "id": 2, "method": "x"})
        assert "cannot reach Spark Pulse" in reply["error"]["message"]
        assert await bridge.forward({"jsonrpc": "2.0", "method": "x"}) == []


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
        bridge = Bridge("http://cp/mcp", None, client)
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
            yield Bridge("http://cp/mcp", None, client)

    async def test_a_modern_tool_call(self, bridge):
        [reply] = await bridge.forward(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_recipes", "arguments": {}, "_meta": _meta()},
            }
        )
        assert reply["result"]["resultType"] == "complete"
        assert reply["result"]["isError"] is False

    async def test_a_legacy_session(self, bridge):
        [init] = await bridge.forward(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
        )
        assert init["result"]["protocolVersion"] == "2025-06-18"
        assert (
            await bridge.forward(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}
            )
            == []
        )
        [reply] = await bridge.forward(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_settings", "arguments": {}},
            }
        )
        assert isinstance(reply["result"]["structuredContent"], dict)


class TestEntryPoint:
    def test_main_runs_the_bridge_against_the_endpoint(self, monkeypatch, capsys):
        seen: list = []

        async def fake_run(endpoint, token):
            seen.append((endpoint, token))

        monkeypatch.setattr(mcp_server, "run", fake_run)
        mcp_server.main("http://spark-01:8100", "tok")
        assert seen == [("http://spark-01:8100/mcp", "tok")]
        assert "http://spark-01:8100/mcp" in capsys.readouterr().err

    def test_an_interrupt_exits_quietly(self, monkeypatch):
        def interrupted(coro):
            coro.close()
            raise KeyboardInterrupt

        monkeypatch.setattr(mcp_server.asyncio, "run", interrupted)
        mcp_server.main("http://x", None)

    async def test_run_wires_stdin_and_stdout(self, monkeypatch, capsys):
        import io
        import sys

        stdin = io.BytesIO(b"")
        monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": stdin})())
        await mcp_server.run("http://127.0.0.1:1/mcp", None)
        assert capsys.readouterr().out == ""

    async def test_run_writes_one_line_per_answer(self, monkeypatch, capsys):
        import io
        import sys

        stdin = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": stdin})())
        await mcp_server.run("http://127.0.0.1:1/mcp", None)
        line = capsys.readouterr().out.strip()
        assert json.loads(line)["id"] == 1
