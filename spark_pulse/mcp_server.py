"""``spark-pulse mcp``: the stdio transport, as a bridge to a control plane.

A client that spawns a process (Claude Desktop, an IDE) talks newline-
delimited JSON-RPC on this process's stdin and stdout; every message is
forwarded to a Spark Pulse control plane's ``/mcp`` endpoint over HTTP and
the answer written back. So the tools, their behaviour and the protocol
eras served are exactly the endpoint's — one implementation, wherever the
control plane runs — and this command needs nothing but the URL and, when
the endpoint is protected, the token.

It used to run the MCP Python SDK locally and call ``127.0.0.1`` with no
credential, which meant it only worked on the control node itself with
auth turned off, and needed an extra installed to do even that.

The bridge is the HTTP *client* the transport describes: it mirrors the
protocol version, the method and the tool name into the headers the server
checks against the body, and a ``notifications/cancelled`` on stdin closes
the in-flight HTTP request, which is how Streamable HTTP cancels. Only
JSON-RPC goes to stdout; everything else goes to stderr.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

META_VERSION = "io.modelcontextprotocol/protocolVersion"
_NAME_FIELD = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


def endpoint_for(url: str, mcp_path: str = "/mcp") -> str:
    """The MCP endpoint for ``url``: as given if it names a path, else the
    control plane's root with the MCP path appended."""
    url = url.rstrip("/")
    return url if urlsplit(url).path else url + "/" + mcp_path.strip("/")


def _header_value(value: str) -> str:
    """A value fit for an HTTP header, Base64-wrapped when it is not."""
    safe = (
        value
        and value == value.strip()
        and all(0x20 <= ord(ch) <= 0x7E for ch in value)
        and not (value.startswith("=?base64?") and value.endswith("?="))
    )
    if safe:
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode() + "?="


def _error(req_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32603, "message": message},
    }


class Bridge:
    """Forwards one JSON-RPC message at a time to an MCP endpoint."""

    def __init__(self, endpoint: str, token: str | None, client: httpx.AsyncClient):
        self.endpoint = endpoint
        self.token = token
        self.client = client
        #: The version a legacy client's ``initialize`` settled on, which its
        #: later requests carry in the header. A modern client says it on
        #: every request, in ``_meta``.
        self.legacy_version: str | None = None

    def headers_for(self, message: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        method = message.get("method")
        params = (
            message.get("params") if isinstance(message.get("params"), dict) else {}
        )
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        version = meta.get(META_VERSION) or (
            None if method == "initialize" else self.legacy_version
        )
        if version:
            headers["MCP-Protocol-Version"] = str(version)
        if isinstance(method, str):
            headers["Mcp-Method"] = method
            field = _NAME_FIELD.get(method)
            if field and isinstance(params.get(field), str):
                headers["Mcp-Name"] = _header_value(params[field])
        return headers

    async def forward(self, message: Any) -> list[dict[str, Any]]:
        """The messages to write back for ``message`` (none for a notification)."""
        req_id = message.get("id") if isinstance(message, dict) else None
        expects_reply = isinstance(message, (dict, list)) and (
            isinstance(message, list) or "id" in message
        )
        try:
            response = await self.client.post(
                self.endpoint,
                content=json.dumps(message),
                headers=self.headers_for(message if isinstance(message, dict) else {}),
            )
        except httpx.HTTPError as exc:
            if not expects_reply:
                return []
            return [
                _error(
                    req_id,
                    f"cannot reach Spark Pulse at {self.endpoint}: {exc}. Is it "
                    "running, and is SPARK_PULSE_URL right?",
                )
            ]
        if response.status_code == 202 or not response.content:
            return []
        replies = self._decode(response)
        if replies is None:
            if not expects_reply:
                return []
            hint = (
                " Set SPARK_PULSE_MCP_TOKEN (or --token) to the control plane's "
                "mcp_api_token."
                if response.status_code == 401
                else ""
            )
            return [
                _error(
                    req_id,
                    f"Spark Pulse answered {response.status_code}: "
                    f"{response.text[:500]}.{hint}",
                )
            ]
        for reply in replies:
            # An error the server raised before it read the request (a 401,
            # a parse failure) has no id; the client needs one to match it.
            if (
                isinstance(message, dict)
                and isinstance(reply, dict)
                and "error" in reply
                and reply.get("id") is None
                and req_id is not None
            ):
                reply["id"] = req_id
                if response.status_code == 401:
                    hint = " (set SPARK_PULSE_MCP_TOKEN or --token)"
                    reply["error"]["message"] += hint
            result = reply.get("result") if isinstance(reply, dict) else None
            if (
                isinstance(message, dict)
                and message.get("method") == "initialize"
                and isinstance(result, dict)
                and result.get("protocolVersion")
            ):
                self.legacy_version = str(result["protocolVersion"])
        return replies

    @staticmethod
    def _decode(response: httpx.Response) -> list[dict[str, Any]] | None:
        kind = response.headers.get("content-type", "")
        try:
            if kind.startswith("text/event-stream"):
                return [
                    json.loads(line[5:].strip())
                    for line in response.text.splitlines()
                    if line.startswith("data:") and line[5:].strip()
                ]
            body = response.json()
        except ValueError:
            return None
        if isinstance(body, list):
            return body
        if isinstance(body, dict) and body.get("jsonrpc") == "2.0":
            return [body]
        return None


async def serve(
    bridge: Bridge,
    read_line: Callable[[], Awaitable[bytes]],
    write: Callable[[dict[str, Any]], None],
) -> None:
    """Pump stdin to the endpoint until end of file.

    Requests run concurrently — a client may interleave unrelated ones — and
    each answer is written whole, one per line, as it arrives.
    """
    in_flight: dict[Any, asyncio.Task] = {}
    lock = asyncio.Lock()

    async def handle(message: Any) -> None:
        for reply in await bridge.forward(message):
            async with lock:
                write(reply)

    while True:
        line = await read_line()
        if not line:
            break
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            async with lock:
                write(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                )
            continue
        if (
            isinstance(message, dict)
            and message.get("method") == "notifications/cancelled"
        ):
            params = message.get("params") or {}
            task = in_flight.pop(params.get("requestId"), None)
            if task is not None:
                task.cancel()  # closing the request is the HTTP cancellation
            continue
        task = asyncio.ensure_future(handle(message))
        if isinstance(message, dict) and "id" in message:
            req_id = message["id"]
            in_flight[req_id] = task
            task.add_done_callback(lambda _t, key=req_id: in_flight.pop(key, None))
    # End of input is the client's shutdown signal: finish what is in flight.
    pending = [t for t in in_flight.values() if not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def run(endpoint: str, token: str | None) -> None:
    timeout = httpx.Timeout(connect=10.0, read=1800.0, write=60.0, pool=None)
    async with httpx.AsyncClient(timeout=timeout) as client:
        bridge = Bridge(endpoint, token, client)

        async def read_line() -> bytes:
            return await asyncio.to_thread(sys.stdin.buffer.readline)

        def write(message: dict[str, Any]) -> None:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

        await serve(bridge, read_line, write)


def main(url: str, token: str | None) -> None:
    """Entry point for ``spark-pulse mcp``."""
    from spark_pulse.config import config

    endpoint = endpoint_for(url, config.mcp_path)
    print(f"Spark Pulse MCP bridge → {endpoint}", file=sys.stderr)
    try:
        asyncio.run(run(endpoint, token))
    except KeyboardInterrupt:
        pass
