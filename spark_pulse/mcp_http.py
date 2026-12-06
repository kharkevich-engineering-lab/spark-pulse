"""MCP (Model Context Protocol) over Streamable HTTP, mounted on the app.

The endpoint lives on the same port as the UI and the REST API and sits
behind the same middleware. It speaks two eras of the protocol, because
clients in the wild speak both:

* **Modern** — revision ``2026-07-28`` — is stateless. There is no
  handshake: every request names its protocol version and the client's
  capabilities in ``params._meta``, mirrors the version, the method and the
  tool name into the ``MCP-Protocol-Version``, ``Mcp-Method`` and
  ``Mcp-Name`` headers (a mismatch is refused, so an intermediary routing on
  a header cannot be told one thing while the server does another), and
  ``server/discover`` says what this server is. Every result carries
  ``resultType`` and the server's identity, and the lists carry caching
  hints.
* **Legacy** — ``2025-11-25`` back to ``2024-11-05`` — opens with
  ``initialize``. Those clients are served statelessly too: this server
  never mints an ``Mcp-Session-Id``, which every one of those revisions
  allows, so there is no session to keep.

Every tool is a request against this app's own REST API (``mcp_tools``),
made in-process over ASGI as the internal caller ``mcp_auth`` recognises.
So MCP behaviour is REST behaviour, a REST refusal comes back as the tool's
error with the endpoint's own explanation intact, and nothing depends on
which port the app happens to listen on.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from typing import Any, Mapping

import httpx

from spark_pulse import mcp_auth
from spark_pulse.config import config
from spark_pulse.mcp_tools import TOOLS, TOOLS_BY_NAME, Tool, validate_arguments
from spark_pulse.version import get_version

logger = logging.getLogger(__name__)

MCP_PATH = config.mcp_path.strip("/")

# ── Versions ─────────────────────────────────────────────────────────────────

#: Revisions served statelessly from per-request ``_meta``.
MODERN_VERSIONS: tuple[str, ...] = ("2026-07-28",)
#: Revisions that open with ``initialize``, newest first.
LEGACY_VERSIONS: tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SUPPORTED_VERSIONS: tuple[str, ...] = MODERN_VERSIONS + LEGACY_VERSIONS
#: What a request with no ``MCP-Protocol-Version`` header is taken to be:
#: the header arrived in 2025-06-18, and the transport says to assume this.
HEADERLESS_VERSION = "2025-03-26"
#: The first revision whose tool results may carry ``structuredContent``.
_STRUCTURED_SINCE = "2025-06-18"

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

# ── Errors ───────────────────────────────────────────────────────────────────

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

#: The HTTP status the modern transport gives each error.
_MODERN_STATUS = {
    PARSE_ERROR: 400,
    INVALID_REQUEST: 400,
    INVALID_PARAMS: 400,
    HEADER_MISMATCH: 400,
    UNSUPPORTED_PROTOCOL_VERSION: 400,
    METHOD_NOT_FOUND: 404,
    INTERNAL_ERROR: 500,
}


class McpError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def payload(self, req_id: Any) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return {"jsonrpc": "2.0", "id": req_id, "error": error}


def _unsupported(requested: Any) -> McpError:
    return McpError(
        UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        {"supported": list(SUPPORTED_VERSIONS), "requested": requested},
    )


# ── What this server is ──────────────────────────────────────────────────────

#: How long a client may treat the tool list as fresh. It changes with an
#: upgrade and nothing else, and ``listChanged`` is false, so this is the
#: only refresh signal a client gets.
TOOLS_TTL_MS = 300_000

CAPABILITIES: dict[str, Any] = {"tools": {"listChanged": False}}

INSTRUCTIONS = (
    "Spark Pulse runs inference engines on a cluster of NVIDIA DGX Spark nodes. "
    "A recipe says what to run; a run (deployment) is one started. To deploy: "
    "list_recipes (check `fit`), plan_deployment to see what would happen, "
    "run_preflight for a ready/slow/blocked verdict, then create_deployment and "
    "poll get_deployment until `phase` is running or error (get_deployment_logs "
    "and get_deployment_events explain an error). A model that is not downloaded "
    "is refused with `missing_model`: use schedule_deployment, or download_model "
    "and model_download_status. Multi-node runs take node addresses from "
    "list_nodes, head first. stop_deployment stops a live run and removes a "
    "finished one. A refused call returns the REST API's own reason as the "
    "tool error; read it before retrying."
)


def server_info() -> dict[str, str]:
    return {"name": "spark-pulse", "title": "Spark Pulse", "version": get_version()}


# ── Tool calls ───────────────────────────────────────────────────────────────

#: Calls that outlived their timeout and are finishing in the background —
#: held so the event loop does not collect them half-done.
_BACKGROUND: set[asyncio.Task] = set()


async def _rest(app: Any, tool: Tool, args: dict[str, Any]) -> httpx.Response:
    method, path, query, body = tool.request(args)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://spark-pulse.internal",
        headers=mcp_auth.internal_headers(),
    ) as client:
        return await client.request(
            method,
            f"/api{path}",
            params=query or None,
            json=body if body is not None else None,
        )


def _decode(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


def _tool_result(data: Any, *, is_error: bool, structured: bool) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, default=str)
    result: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if structured and not isinstance(data, str):
        result["structuredContent"] = data
    return result


async def call_tool(app: Any, name: str, args: Any, *, version: str) -> dict[str, Any]:
    """Run one tool. Raises :class:`McpError` only for an unknown tool.

    Everything else — bad arguments, a refusal from the REST API, a call
    that outlives its timeout — is a *tool execution* error, returned with
    ``isError`` so the model reads the reason and can correct itself.
    """
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise McpError(INVALID_PARAMS, f"Unknown tool: {name}")
    args = {} if args is None else args
    # Modern results may carry any JSON value as structured content; the
    # revisions that introduced it allowed only an object.
    modern = version in MODERN_VERSIONS
    structured_ok = version >= _STRUCTURED_SINCE

    def structured_for(data: Any) -> bool:
        return structured_ok and (modern or isinstance(data, dict))

    problem = validate_arguments(tool, args)
    if problem:
        return _tool_result(
            f"Invalid arguments: {problem}", is_error=True, structured=False
        )

    task = asyncio.ensure_future(_rest(app, tool, args))
    try:
        # Shielded: a timeout ends the *wait*, not the work. A deploy or an
        # agent install cancelled halfway would leave the nodes in a state
        # nobody asked for, so it finishes and the caller is told so.
        response = await asyncio.wait_for(asyncio.shield(task), tool.timeout)
    except asyncio.TimeoutError:
        _BACKGROUND.add(task)
        task.add_done_callback(_BACKGROUND.discard)
        logger.warning("MCP tool %s still running after %ss", name, tool.timeout)
        return _tool_result(
            f"{name} is still running after {tool.timeout:g}s and is finishing "
            "in the background. Read the outcome with the matching list or get "
            "tool rather than calling this again.",
            is_error=False,
            structured=False,
        )
    except Exception as exc:  # the app raised instead of answering
        logger.exception("MCP tool %s failed", name)
        return _tool_result(f"{name} failed: {exc}", is_error=True, structured=False)

    data = _decode(response)
    if response.status_code >= 400:
        detail = data.get("detail", data) if isinstance(data, dict) else data
        logger.info("MCP tool %s refused: %s", name, response.status_code)
        error = {"status": response.status_code, "detail": detail}
        return _tool_result(error, is_error=True, structured=structured_for(error))
    return _tool_result(data, is_error=False, structured=structured_for(data))


# ── Requests ─────────────────────────────────────────────────────────────────


def _decode_header_value(value: str) -> str | None:
    """A header value with the transport's Base64 sentinel undone."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
    return value


def _check_modern_headers(
    headers: Mapping[str, str], method: str, params: dict, version: str
) -> None:
    """The modern transport's header–body agreement, or :class:`McpError`."""
    header_version = headers.get("mcp-protocol-version")
    if header_version is None:
        raise McpError(HEADER_MISMATCH, "Missing MCP-Protocol-Version header")
    if header_version != version:
        raise McpError(
            HEADER_MISMATCH,
            f"Header mismatch: MCP-Protocol-Version '{header_version}' does not "
            f"match _meta protocolVersion '{version}'",
        )
    header_method = headers.get("mcp-method")
    if header_method is None:
        raise McpError(HEADER_MISMATCH, "Missing Mcp-Method header")
    if header_method != method:
        raise McpError(
            HEADER_MISMATCH,
            f"Header mismatch: Mcp-Method '{header_method}' does not match "
            f"body method '{method}'",
        )
    name_field = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
    if method in name_field:
        raw = headers.get("mcp-name")
        if raw is None:
            raise McpError(HEADER_MISMATCH, "Missing Mcp-Name header")
        expected = params.get(name_field[method])
        decoded = _decode_header_value(raw)
        if decoded != expected:
            raise McpError(
                HEADER_MISMATCH,
                f"Header mismatch: Mcp-Name '{raw}' does not match body value "
                f"'{expected}'",
            )


def _era(
    method: str, params: dict, headers: Mapping[str, str] | None
) -> tuple[bool, str]:
    """``(modern, version)`` for one request, or :class:`McpError`.

    ``headers`` is ``None`` when there is no HTTP layer (a direct call), in
    which case there is nothing to cross-check.
    """
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    meta_version = meta.get(META_VERSION)
    if method == "initialize":
        return False, ""  # the handshake negotiates its own version
    if meta_version is not None:
        if meta_version not in MODERN_VERSIONS:
            raise _unsupported(meta_version)
        if headers is not None:
            _check_modern_headers(headers, method, params, meta_version)
        if not isinstance(meta.get(META_CAPABILITIES), dict):
            raise McpError(
                INVALID_PARAMS, f"Missing required _meta field: {META_CAPABILITIES}"
            )
        return True, meta_version
    header_version = headers.get("mcp-protocol-version") if headers else None
    if header_version is None:
        return False, HEADERLESS_VERSION
    if header_version in LEGACY_VERSIONS:
        return False, header_version
    if header_version in MODERN_VERSIONS:
        raise McpError(INVALID_PARAMS, f"Missing required _meta field: {META_VERSION}")
    raise _unsupported(header_version)


def _initialize(params: dict) -> dict[str, Any]:
    requested = params.get("protocolVersion")
    version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": CAPABILITIES,
        "serverInfo": server_info(),
        "instructions": INSTRUCTIONS,
    }


async def _dispatch(
    method: str, params: dict, *, modern: bool, version: str, app: Any
) -> dict[str, Any]:
    cacheable = {"ttlMs": TOOLS_TTL_MS, "cacheScope": "public"} if modern else {}
    if method == "initialize" and not modern:
        return _initialize(params)
    if method == "ping" and not modern:
        return {}
    if method == "server/discover":
        return {
            "supportedVersions": list(SUPPORTED_VERSIONS),
            "capabilities": CAPABILITIES,
            "instructions": INSTRUCTIONS,
            "ttlMs": TOOLS_TTL_MS,
            "cacheScope": "public",
        }
    if method == "tools/list":
        # One page. A cursor can only have come from somewhere else.
        if params.get("cursor") is not None:
            raise McpError(INVALID_PARAMS, "Invalid cursor")
        return {"tools": [tool.definition() for tool in TOOLS], **cacheable}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            raise McpError(INVALID_PARAMS, "tools/call needs a tool name")
        return await call_tool(app, name, params.get("arguments"), version=version)
    # No resources or prompts are offered, and no capability says otherwise;
    # an empty answer still beats an error to a client that asks anyway.
    if method in ("resources/list", "resources/templates/list", "prompts/list"):
        key = {
            "resources/list": "resources",
            "resources/templates/list": "resourceTemplates",
            "prompts/list": "prompts",
        }[method]
        return {key: [], **cacheable}
    raise McpError(METHOD_NOT_FOUND, f"Method not found: {method}")


async def handle_message(
    message: Any, *, headers: Mapping[str, str] | None = None, app: Any = None
) -> tuple[int, dict[str, Any] | None]:
    """Serve one JSON-RPC message: ``(http_status, body)``.

    ``body`` is ``None`` for a notification or a response, which the
    transport acknowledges with ``202`` and nothing else.
    """
    if app is None:
        from spark_pulse.app import app as default_app

        app = default_app
    if not isinstance(message, dict):
        return 400, McpError(INVALID_REQUEST, "Invalid Request").payload(None)
    req_id = message.get("id")
    method = message.get("method")
    if method is None and ("result" in message or "error" in message):
        return 202, None  # a response; this server never asks for one
    if "id" not in message:
        return 202, None  # a notification: initialized, cancelled, …
    modern = False
    try:
        if req_id is None or not isinstance(method, str):
            raise McpError(INVALID_REQUEST, "Invalid Request")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            raise McpError(INVALID_PARAMS, "params must be an object")
        modern, version = _era(method, params, headers)
        result = await _dispatch(
            method, params, modern=modern, version=version, app=app
        )
    except McpError as exc:
        status = (
            _MODERN_STATUS.get(exc.code, 400)
            if modern or _is_modern_error(exc)
            else 200
        )
        return status, exc.payload(req_id)
    if modern:
        result = {
            "resultType": "complete",
            **result,
            "_meta": {**result.get("_meta", {}), META_SERVER_INFO: server_info()},
        }
    elif method == "server/discover":
        result = {
            "resultType": "complete",
            **result,
            "_meta": {META_SERVER_INFO: server_info()},
        }
    return 200, {"jsonrpc": "2.0", "id": req_id, "result": result}


def _is_modern_error(exc: McpError) -> bool:
    """Errors only a modern exchange produces, answered with the modern status
    even when the request never got as far as being recognised as modern."""
    return exc.code in (HEADER_MISMATCH, UNSUPPORTED_PROTOCOL_VERSION) or (
        exc.code == INVALID_PARAMS and "_meta" in exc.message
    )


async def handle_http(
    raw: bytes, headers: Mapping[str, str], app: Any
) -> tuple[int, Any]:
    """Serve one POST body: ``(http_status, body or None)``."""
    lowered = {k.lower(): v for k, v in headers.items()}
    try:
        message = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return 400, McpError(PARSE_ERROR, "Parse error").payload(None)
    if isinstance(message, list):
        # Batches existed in 2025-03-26 only; a modern client never sends one.
        if lowered.get("mcp-protocol-version") in MODERN_VERSIONS or not message:
            return 400, McpError(
                INVALID_REQUEST, "Batch requests are not supported"
            ).payload(None)
        replies = []
        for item in message:
            _status, reply = await handle_message(item, headers=lowered, app=app)
            if reply is not None:
                replies.append(reply)
        return (200, replies) if replies else (202, None)
    return await handle_message(message, headers=lowered, app=app)
