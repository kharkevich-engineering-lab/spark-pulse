"""``spark-pulse mcp``: the stdio transport, as a bridge to a control plane.

A client that spawns a process (Claude Desktop, an IDE) talks newline-
delimited JSON-RPC on this process's stdin and stdout; every message is
forwarded to a Spark Pulse control plane's ``/mcp`` endpoint over HTTP and
each answer written back as it arrives. So the tools, their behaviour and
the protocol eras served are exactly the endpoint's — one implementation,
wherever the control plane runs — and this command needs nothing but the URL.

The bridge is the HTTP *client* the transport describes:

* it mirrors the protocol version, the method and the name into the headers
  the server checks against the body;
* an answer that is an SSE stream is relayed message by message — progress,
  then the result; or, for ``subscriptions/listen``, for as long as the
  stream lives — and a ``notifications/cancelled`` on stdin closes it, which is
  how Streamable HTTP cancels;
* when the control plane has sign-in on, it is an **OAuth client**, the way a
  native app is one (RFC 8252): the first ``401`` sends it through discovery,
  registration and a browser sign-in with PKCE, the code arriving on a
  loopback port, and the tokens it gets are kept 0600 under
  ``~/.config/spark-pulse`` and refreshed as they expire.

Only JSON-RPC goes to stdout; everything else goes to stderr.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import webbrowser
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

META_VERSION = "io.modelcontextprotocol/protocolVersion"
_NAME_FIELD = {
    "tools/call": "name",
    "prompts/get": "name",
    "resources/read": "uri",
    "tasks/get": "taskId",
    "tasks/update": "taskId",
    "tasks/cancel": "taskId",
}
#: How long the bridge waits for the operator to finish signing in.
LOGIN_SECONDS = 300.0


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


def _log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ── Tokens on disk ───────────────────────────────────────────────────────────


def default_store_path() -> Path:
    return Path.home() / ".config" / "spark-pulse" / "mcp-bridge.json"


class TokenStore:
    """What the bridge holds for each endpoint: its client id and its tokens.

    One file, 0600 from the moment it exists, because it holds refresh tokens.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_store_path()

    def _all(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def load(self, endpoint: str) -> dict[str, Any]:
        entry = self._all().get(endpoint)
        return entry if isinstance(entry, dict) else {}

    def save(self, endpoint: str, entry: dict[str, Any]) -> None:
        data = self._all()
        data[endpoint] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2)
        os.chmod(self.path, 0o600)


# ── OAuth ────────────────────────────────────────────────────────────────────


class LoginError(RuntimeError):
    """Signing in did not work; the message says why, for the operator."""


def _challenge_param(header: str, name: str) -> str | None:
    found = re.search(rf'{name}="([^"]*)"', header or "")
    return found.group(1) if found else None


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class _Callback:
    """A one-shot loopback listener for the authorization redirect."""

    def __init__(self) -> None:
        self.result: asyncio.Future = asyncio.get_running_loop().create_future()
        self.server: asyncio.AbstractServer | None = None
        self.port = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            line = (await reader.readline()).decode("latin-1")
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass
            parts = line.split(" ")
            target = parts[1] if len(parts) > 1 else "/"
            query = {k: v[0] for k, v in parse_qs(urlsplit(target).query).items()}
            ok = "code" in query
            body = (
                "Spark Pulse: signed in. You can close this tab."
                if ok
                else "Spark Pulse: sign-in did not complete. You can close this tab."
            ).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
            if urlsplit(target).path == "/callback" and not self.result.done():
                self.result.set_result(query)
        finally:
            writer.close()

    def close(self) -> None:
        if self.server is not None:
            self.server.close()


class OAuth:
    """The bridge's OAuth client for one endpoint."""

    def __init__(
        self,
        endpoint: str,
        client: httpx.AsyncClient,
        store: TokenStore | None = None,
        open_browser: Callable[[str], Any] = webbrowser.open,
    ) -> None:
        self.endpoint = endpoint
        self.client = client
        self.store = store or TokenStore()
        self.open_browser = open_browser
        self._lock = asyncio.Lock()

    @property
    def access_token(self) -> str | None:
        return self.store.load(self.endpoint).get("access_token") or None

    async def authorize(self, challenge: str, stale: str | None) -> bool:
        """Get a usable token after a 401: refresh, else sign in.

        ``stale`` is the token the 401 answered; when another request already
        replaced it, nothing more is needed. Returns whether there is a token
        to retry with.
        """
        async with self._lock:
            if self.access_token and self.access_token != stale:
                return True
            if await self.refresh():
                return True
            try:
                await self.login(challenge)
            except (LoginError, httpx.HTTPError) as exc:
                _log(f"Spark Pulse: sign-in failed: {exc}")
                return False
            return True

    async def refresh(self) -> bool:
        entry = self.store.load(self.endpoint)
        if not entry.get("refresh_token") or not entry.get("token_endpoint"):
            return False
        try:
            response = await self.client.post(
                entry["token_endpoint"],
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": entry["refresh_token"],
                    "client_id": entry["client_id"],
                    "resource": entry["resource"],
                },
            )
        except httpx.HTTPError:
            return False
        if response.status_code != 200:
            return False
        self._keep(entry, response.json())
        return True

    def _keep(self, entry: dict[str, Any], tokens: dict[str, Any]) -> None:
        entry = {
            **entry,
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token", entry.get("refresh_token")),
        }
        self.store.save(self.endpoint, entry)

    async def _json(self, url: str) -> dict[str, Any]:
        response = await self.client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            raise LoginError(f"{url} answered {response.status_code}")
        try:
            document = response.json()
        except ValueError:
            raise LoginError(f"{url} is not JSON") from None
        if not isinstance(document, dict):
            raise LoginError(f"{url} is not a metadata document")
        return document

    async def login(self, challenge: str) -> None:
        """Discovery, registration, the browser, the code, the tokens."""
        parts = urlsplit(self.endpoint)
        metadata_url = _challenge_param(challenge, "resource_metadata") or (
            f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource"
            f"{parts.path}"
        )
        resource_doc = await self._json(metadata_url)
        servers = resource_doc.get("authorization_servers") or []
        if not servers:
            raise LoginError("the control plane names no authorization server")
        issuer = str(servers[0]).rstrip("/")
        resource = str(resource_doc.get("resource") or self.endpoint)
        server = await self._json(f"{issuer}/.well-known/oauth-authorization-server")
        if str(server.get("issuer", "")).rstrip("/") != issuer:
            raise LoginError("the authorization server's issuer does not match")
        if "S256" not in (server.get("code_challenge_methods_supported") or []):
            raise LoginError("the authorization server does not support PKCE S256")

        entry = self.store.load(self.endpoint)
        client_id = entry.get("client_id") if entry.get("issuer") == issuer else None
        if not client_id:
            registration = server.get("registration_endpoint")
            if not registration:
                raise LoginError("the authorization server offers no registration")
            answer = await self.client.post(
                registration,
                json={
                    "client_name": "Spark Pulse MCP bridge",
                    "redirect_uris": ["http://127.0.0.1/callback"],
                    "token_endpoint_auth_method": "none",
                    "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"],
                    "application_type": "native",
                },
            )
            if answer.status_code != 201:
                raise LoginError(f"registration answered {answer.status_code}")
            client_id = answer.json()["client_id"]

        callback = _Callback()
        await callback.start()
        try:
            redirect_uri = f"http://127.0.0.1:{callback.port}/callback"
            verifier, code_challenge = _pkce()
            state = secrets.token_urlsafe(24)
            scope = _challenge_param(challenge, "scope") or " ".join(
                server.get("scopes_supported") or []
            )
            url = (
                server["authorization_endpoint"]
                + "?"
                + urlencode(
                    {
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": redirect_uri,
                        "code_challenge": code_challenge,
                        "code_challenge_method": "S256",
                        "state": state,
                        "scope": scope,
                        "resource": resource,
                    }
                )
            )
            _log(f"Spark Pulse: sign in to connect this MCP client:\n  {url}")
            self.open_browser(url)
            try:
                query = await asyncio.wait_for(callback.result, LOGIN_SECONDS)
            except asyncio.TimeoutError:
                raise LoginError("nobody signed in within five minutes") from None
        finally:
            callback.close()

        # RFC 9207: an answer from another issuer is acted on not at all.
        if server.get("authorization_response_iss_parameter_supported") and (
            str(query.get("iss", "")).rstrip("/") != issuer
        ):
            raise LoginError("the authorization response came from another issuer")
        if query.get("state") != state:
            raise LoginError("the authorization response does not match the request")
        if "error" in query:
            raise LoginError(query.get("error_description") or query["error"])
        response = await self.client.post(
            server["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": query.get("code", ""),
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": resource,
            },
        )
        if response.status_code != 200:
            raise LoginError(f"the token endpoint answered {response.status_code}")
        self._keep(
            {
                "issuer": issuer,
                "client_id": client_id,
                "token_endpoint": server["token_endpoint"],
                "resource": resource,
            },
            response.json(),
        )
        _log("Spark Pulse: signed in.")


# ── Forwarding ───────────────────────────────────────────────────────────────


async def _sse_messages(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Each JSON message on an SSE stream, as it arrives."""
    data: list[str] = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            data.append(line[5:].strip())
        elif line == "":
            if data:
                try:
                    message = json.loads("\n".join(data))
                except ValueError:
                    message = None
                data = []
                if isinstance(message, dict):
                    yield message
    if data:
        try:
            message = json.loads("\n".join(data))
        except ValueError:
            return
        if isinstance(message, dict):
            yield message


class Bridge:
    """Forwards one JSON-RPC message at a time to an MCP endpoint."""

    def __init__(
        self,
        endpoint: str,
        client: httpx.AsyncClient | None,
        oauth: OAuth | None = None,
    ):
        self.endpoint = endpoint
        self.client = client
        self.oauth = oauth
        #: The version a legacy client's ``initialize`` settled on, which its
        #: later requests carry in the header. A modern client says it on
        #: every request, in ``_meta``.
        self.legacy_version: str | None = None

    def headers_for(self, message: dict[str, Any]) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        token = self.oauth.access_token if self.oauth else None
        if token:
            headers["Authorization"] = f"Bearer {token}"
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

    async def forward(self, message: Any) -> AsyncIterator[dict[str, Any]]:
        """The messages to write back for ``message``, as they arrive."""
        req_id = message.get("id") if isinstance(message, dict) else None
        expects_reply = isinstance(message, (dict, list)) and (
            isinstance(message, list) or "id" in message
        )
        body = json.dumps(message)
        for attempt in (1, 2):
            headers = self.headers_for(message if isinstance(message, dict) else {})
            try:
                async with self.client.stream(
                    "POST", self.endpoint, content=body, headers=headers
                ) as response:
                    if (
                        response.status_code == 401
                        and self.oauth is not None
                        and attempt == 1
                    ):
                        await response.aread()
                        challenge = response.headers.get("www-authenticate", "")
                        stale = headers.get("Authorization", "")[7:] or None
                        if await self.oauth.authorize(challenge, stale):
                            continue
                    async for reply in self._replies(
                        response, message, req_id, expects_reply
                    ):
                        yield reply
                    return
            except httpx.HTTPError as exc:
                if expects_reply:
                    yield _error(
                        req_id,
                        f"cannot reach Spark Pulse at {self.endpoint}: {exc}. Is it "
                        "running, and is SPARK_PULSE_URL right?",
                    )
                return

    async def _replies(
        self,
        response: httpx.Response,
        message: Any,
        req_id: Any,
        expects_reply: bool,
    ) -> AsyncIterator[dict[str, Any]]:
        if response.status_code == 202:
            return
        kind = response.headers.get("content-type", "")
        if kind.startswith("text/event-stream"):
            async for reply in _sse_messages(response):
                self._note(message, reply, req_id, response.status_code)
                yield reply
            return
        raw = await response.aread()
        if not raw:
            return
        try:
            decoded = json.loads(raw)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict) and decoded.get("jsonrpc") == "2.0":
            replies = [decoded]
        elif isinstance(decoded, list):
            replies = decoded
        else:
            if expects_reply:
                hint = (
                    " Sign-in did not complete; run the bridge where a browser "
                    "can open, or check the control plane's sign-in."
                    if response.status_code == 401
                    else ""
                )
                yield _error(
                    req_id,
                    f"Spark Pulse answered {response.status_code}: "
                    f"{raw[:500].decode('utf-8', 'replace')}.{hint}",
                )
            return
        for reply in replies:
            self._note(message, reply, req_id, response.status_code)
            yield reply

    def _note(self, message: Any, reply: Any, req_id: Any, status: int) -> None:
        if not isinstance(message, dict) or not isinstance(reply, dict):
            return
        # An error the server raised before it read the request (a parse
        # failure) has no id; the client needs one to match it.
        if "error" in reply and reply.get("id") is None and req_id is not None:
            reply["id"] = req_id
        result = reply.get("result")
        if (
            message.get("method") == "initialize"
            and isinstance(result, dict)
            and result.get("protocolVersion")
        ):
            self.legacy_version = str(result["protocolVersion"])


async def serve(
    bridge: Bridge,
    read_line: Callable[[], Awaitable[bytes]],
    write: Callable[[dict[str, Any]], None],
) -> None:
    """Pump stdin to the endpoint until end of file.

    Requests run concurrently — a client may interleave unrelated ones, and a
    listen stream stays open beside them — and each message is written whole,
    one per line, as it arrives.
    """
    in_flight: dict[Any, asyncio.Task] = {}
    listening: set[asyncio.Task] = set()
    everything: set[asyncio.Task] = set()
    lock = asyncio.Lock()

    async def handle(message: Any) -> None:
        async for reply in bridge.forward(message):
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
        everything.add(task)
        task.add_done_callback(everything.discard)
        if isinstance(message, dict) and message.get("method") == (
            "subscriptions/listen"
        ):
            listening.add(task)
            task.add_done_callback(listening.discard)
        if isinstance(message, dict) and "id" in message:
            req_id = message["id"]
            in_flight[req_id] = task
            task.add_done_callback(lambda _t, key=req_id: in_flight.pop(key, None))
    # End of input is the client's shutdown signal: finish what is in flight,
    # except listen streams, which would never end on their own.
    for task in list(listening):
        task.cancel()
    if everything:
        await asyncio.gather(*everything, return_exceptions=True)


async def run(endpoint: str, store: TokenStore | None = None) -> None:
    timeout = httpx.Timeout(connect=10.0, read=1800.0, write=60.0, pool=None)
    async with httpx.AsyncClient(timeout=timeout) as client:
        bridge = Bridge(endpoint, client, OAuth(endpoint, client, store))

        async def read_line() -> bytes:
            return await asyncio.to_thread(sys.stdin.buffer.readline)

        def write(message: dict[str, Any]) -> None:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()

        await serve(bridge, read_line, write)


def main(url: str) -> None:
    """Entry point for ``spark-pulse mcp``."""
    from spark_pulse.config import config

    endpoint = endpoint_for(url, config.mcp_path)
    _log(f"Spark Pulse MCP bridge → {endpoint}")
    try:
        asyncio.run(run(endpoint))
    except KeyboardInterrupt:
        pass
