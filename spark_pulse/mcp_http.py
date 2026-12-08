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
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping

import httpx

from spark_pulse import (
    mcp_auth,
    mcp_confirm,
    mcp_listen,
    mcp_prompts,
    mcp_resources,
    mcp_tasks,
)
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
MISSING_CLIENT_CAPABILITY = -32021
UNSUPPORTED_PROTOCOL_VERSION = -32022

#: The HTTP status the modern transport gives each error.
_MODERN_STATUS = {
    PARSE_ERROR: 400,
    INVALID_REQUEST: 400,
    INVALID_PARAMS: 400,
    HEADER_MISMATCH: 400,
    MISSING_CLIENT_CAPABILITY: 400,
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

#: How long a client may treat a list as fresh. The tools, prompts and
#: resources change with an upgrade and nothing else, and no ``listChanged``
#: is offered, so this is the only refresh signal a client gets.
TOOLS_TTL_MS = 300_000


def capabilities(*, modern: bool) -> dict[str, Any]:
    """What this server offers, as each era can use it.

    Resource subscriptions arrive through ``subscriptions/listen``, which only
    the modern revision has (a 2025 client would send ``resources/subscribe``,
    which is not served), and the Tasks extension is defined for 2026 alone.
    """
    caps: dict[str, Any] = {
        "tools": {"listChanged": False},
        "resources": {"subscribe": modern, "listChanged": False},
        "prompts": {"listChanged": False},
        "completions": {},
    }
    if modern:
        caps["extensions"] = {mcp_tasks.EXTENSION: {}}
    return caps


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
    "tool error; read it before retrying. The state is also readable as "
    "spark-pulse:// resources, and the prompts cover deploying, diagnosing, "
    "checking the cluster and benchmarking."
)


def server_info() -> dict[str, str]:
    return {"name": "spark-pulse", "title": "Spark Pulse", "version": get_version()}


# ── One request ──────────────────────────────────────────────────────────────

Emit = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class Call:
    """What one request is: who sent it, under which revision, able to
    receive what, and where its notifications go."""

    app: Any
    version: str
    modern: bool
    capabilities: dict[str, Any] = field(default_factory=dict)
    principal: dict[str, Any] | None = None
    progress_token: Any = None
    #: Sends a notification on this request's stream; None without one.
    emit: Emit | None = None
    _progress: float = 0.0

    @property
    def subject(self) -> str:
        return mcp_auth.subject(self.principal)

    @property
    def has_tasks(self) -> bool:
        extensions = self.capabilities.get("extensions")
        return (
            self.modern
            and isinstance(extensions, dict)
            and isinstance(extensions.get(mcp_tasks.EXTENSION), dict)
        )

    async def progress(self, message: str, total: float | None = None) -> None:
        """One progress notification, if the client asked for them. The
        value only ever increases, as the spec requires."""
        if self.emit is None or self.progress_token is None:
            return
        self._progress += 1
        params: dict[str, Any] = {
            "progressToken": self.progress_token,
            "progress": self._progress,
            "message": message,
        }
        if total is not None:
            params["total"] = total
        await self.emit(
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": params}
        )


# ── Tool calls ───────────────────────────────────────────────────────────────

#: Calls that outlived their timeout and are finishing in the background —
#: held so the event loop does not collect them half-done.
_BACKGROUND: set[asyncio.Task] = set()

#: Between two "still running" notes for a call that reports nothing else.
HEARTBEAT_SECONDS = 5.0


async def _rest(
    app: Any, tool: Tool, args: dict[str, Any], principal: dict[str, Any] | None = None
) -> httpx.Response:
    method, path, query, body = tool.request(args)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://spark-pulse.internal",
        headers=mcp_auth.internal_headers(principal),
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


async def _read(call: Call, name: str, args: dict[str, Any]) -> tuple[int, Any]:
    """A read-only tool, as the follower and the resources use it."""
    response = await _rest(call.app, TOOLS_BY_NAME[name], args, call.principal)
    return response.status_code, _decode(response)


def _refusal(response: httpx.Response, data: Any) -> dict[str, Any]:
    detail = data.get("detail", data) if isinstance(data, dict) else data
    return {"status": response.status_code, "detail": detail}


async def _start(call: Call, tool: Tool, args: dict[str, Any]) -> asyncio.Task:
    return asyncio.ensure_future(_rest(call.app, tool, args, call.principal))


async def _wait_with_heartbeat(
    call: Call, name: str, task: asyncio.Task, budget: float
) -> httpx.Response:
    """Wait for the REST call (shielded), noting progress while it runs.
    Raises ``asyncio.TimeoutError`` past ``budget``."""
    started = time.monotonic()
    deadline = started + budget
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise asyncio.TimeoutError
        wait = min(remaining, HEARTBEAT_SECONDS) if call.emit else remaining
        try:
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.CancelledError:
            # The client closed the stream. That cancels the wait; the work
            # finishes, held so it is not collected half-done.
            _BACKGROUND.add(task)
            task.add_done_callback(_BACKGROUND.discard)
            raise
        except asyncio.TimeoutError:
            # The call itself may have ended by raising TimeoutError (a
            # socket or agent timeout inside the app): that is its outcome,
            # not this wait's, and looping on it would spin without yielding.
            if task.done():
                failure = task.exception()
                if failure is not None:
                    # Not TimeoutError: the caller reads that as "still
                    # running", and this call is over.
                    raise RuntimeError(
                        f"the request timed out inside the app: {failure!r}"
                    ) from failure
                return task.result()
            if time.monotonic() >= deadline:
                raise
            await call.progress(f"{name} running ({time.monotonic() - started:.0f}s)")


async def call_tool(
    app: Any,
    name: str,
    args: Any,
    *,
    version: str,
    call: Call | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one tool. Raises :class:`McpError` only for an unknown tool or a
    ``requestState`` that fails verification.

    Everything else — bad arguments, a refusal from the REST API, a call
    that outlives its timeout — is a *tool execution* error, returned with
    ``isError`` so the model reads the reason and can correct itself.
    """
    if call is None:
        call = Call(app=app, version=version, modern=version in MODERN_VERSIONS)
    params = params or {}
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise McpError(INVALID_PARAMS, f"Unknown tool: {name}")
    args = {} if args is None else args
    # Modern results may carry any JSON value as structured content; the
    # revisions that introduced it allowed only an object.
    structured_ok = version >= _STRUCTURED_SINCE

    def structured_for(data: Any) -> bool:
        return structured_ok and (call.modern or isinstance(data, dict))

    def result(data: Any, *, is_error: bool) -> dict[str, Any]:
        return _tool_result(data, is_error=is_error, structured=structured_for(data))

    problem = validate_arguments(tool, args)
    if problem:
        return _tool_result(
            f"Invalid arguments: {problem}", is_error=True, structured=False
        )

    # A destructive call is confirmed first, by a client that can ask.
    if mcp_confirm.applies(tool, call.capabilities, modern=call.modern):
        verdict = mcp_confirm.answer(params)
        if "requestState" in params or verdict is not None:
            try:
                # The table is in the database: off the event loop.
                state = await asyncio.to_thread(
                    mcp_confirm.read_state,
                    params.get("requestState"),
                    tool=tool,
                    args=args,
                    subject=call.subject,
                )
            except mcp_confirm.StateError as exc:
                raise McpError(INVALID_PARAMS, f"Invalid requestState: {exc}")
            except Exception:  # the database, in HA mode: no details to the caller
                logger.exception("MCP confirmation state could not be read")
                raise McpError(
                    INTERNAL_ERROR, "The confirmation state is unavailable; try again"
                )
            if verdict is None:
                return mcp_confirm.ask(tool, args, subject=call.subject)
            try:
                await asyncio.to_thread(mcp_confirm.consume, state)
            except mcp_confirm.StateError as exc:
                raise McpError(INVALID_PARAMS, f"Invalid requestState: {exc}")
            except Exception:  # the database, in HA mode: no details to the caller
                logger.exception("MCP confirmation state could not be read")
                raise McpError(
                    INTERNAL_ERROR, "The confirmation state is unavailable; try again"
                )
            if verdict != "yes":
                reason = verdict.split(": ", 1)[1]
                return result(
                    f"{name} was not run: the operator {reason}. Nothing changed.",
                    is_error=False,
                )
        else:
            return mcp_confirm.ask(tool, args, subject=call.subject)

    spec = mcp_tasks.FOLLOWS.get(tool.name)

    # A client with the Tasks extension gets a handle for anything long.
    if call.has_tasks and (spec or tool.timeout > mcp_tasks.LONG_CALL_SECONDS):

        async def work(report: mcp_tasks.Report) -> dict[str, Any]:
            task = await _start(call, tool, args)
            # Shielded: cancelling the task stops the following, not the work.
            response = await asyncio.shield(task)
            data = _decode(response)
            if response.status_code >= 400:
                return result(_refusal(response, data), is_error=True)
            if spec is None:
                return result(data, is_error=False)
            outcome, ended, failed = await mcp_tasks.follow(
                spec,
                data,
                read=lambda n, a: _read(call, n, a),
                report=report,
            )
            followed = mcp_tasks.followed_result(data, outcome)
            if not ended:
                followed["note"] = (
                    f"stopped following: the operation could no longer be read "
                    f"with {spec.tool}"
                )
            return result(followed, is_error=failed)

        record = await mcp_tasks.start(call.subject, work, message=f"{name} started")
        return {"resultType": "task", **record.wire()}

    task = await _start(call, tool, args)
    started = time.monotonic()
    try:
        # Shielded: a timeout ends the *wait*, not the work. A deploy or an
        # agent install cancelled halfway would leave the nodes in a state
        # nobody asked for, so it finishes and the caller is told so.
        response = await _wait_with_heartbeat(call, name, task, tool.timeout)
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
        logger.info("MCP tool %s refused: %s", name, response.status_code)
        return result(_refusal(response, data), is_error=True)

    # A client watching progress sees a started operation through to its end,
    # within what is left of the tool's budget.
    if spec is not None and call.emit is not None and call.progress_token is not None:
        remaining = tool.timeout - (time.monotonic() - started)
        outcome, ended, failed = await mcp_tasks.follow(
            spec,
            data,
            read=lambda n, a: _read(call, n, a),
            report=call.progress,
            deadline=time.monotonic() + max(0.0, remaining),
        )
        followed = mcp_tasks.followed_result(data, outcome)
        if not ended:
            followed["note"] = (
                f"still in progress after {tool.timeout:g}s; read it with "
                f"{spec.tool}"
            )
        return result(followed, is_error=failed)
    return result(data, is_error=False)


# ── Resources, prompts, completion ───────────────────────────────────────────


async def read_resource(call: Call, uri: Any) -> dict[str, Any]:
    """``resources/read``: the tool behind the URI, as JSON contents."""
    resolved = mcp_resources.resolve(uri)
    if resolved is None:
        raise McpError(INVALID_PARAMS, "Resource not found", {"uri": uri})
    resource, variables = resolved
    status, data = await _read(call, resource.tool, resource.tool_arguments(variables))
    if status == 404:
        raise McpError(INVALID_PARAMS, "Resource not found", {"uri": uri})
    if status >= 400:
        detail = data.get("detail", data) if isinstance(data, dict) else data
        raise McpError(
            INTERNAL_ERROR, "Resource could not be read", {"uri": uri, "detail": detail}
        )
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(data, default=str),
            }
        ],
        "ttlMs": resource.ttl_ms,
        "cacheScope": "private",
    }


async def get_prompt(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    prompt = mcp_prompts.PROMPTS_BY_NAME.get(name) if isinstance(name, str) else None
    if prompt is None:
        raise McpError(INVALID_PARAMS, f"Unknown prompt: {name}")
    args = params.get("arguments") or {}
    if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
        raise McpError(INVALID_PARAMS, "Prompt arguments must be strings")
    missing = prompt.missing(args)
    if missing:
        raise McpError(
            INVALID_PARAMS, f"Missing required arguments: {', '.join(missing)}"
        )
    messages: list[dict[str, Any]] = []
    if prompt.embed:
        uri = mcp_resources.uri_for(prompt.embed, **args)
        try:
            read = await read_resource(call, uri)
        except McpError as exc:
            raise McpError(
                INVALID_PARAMS, f"{name}: cannot read {uri}: {exc.message}"
            ) from None
        messages.append(
            {
                "role": "user",
                "content": {"type": "resource", "resource": read["contents"][0]},
            }
        )
    messages.append(
        {"role": "user", "content": {"type": "text", "text": prompt.render(args)}}
    )
    return {"description": prompt.description, "messages": messages}


async def complete(call: Call, params: dict[str, Any]) -> dict[str, Any]:
    """``completion/complete`` for a prompt argument or a template variable."""
    ref = params.get("ref") if isinstance(params.get("ref"), dict) else {}
    argument = (
        params.get("argument") if isinstance(params.get("argument"), dict) else {}
    )
    variable = argument.get("name")
    typed = argument.get("value") or ""
    if not isinstance(variable, str) or not isinstance(typed, str):
        raise McpError(INVALID_PARAMS, "completion needs argument.name and .value")
    template = None
    if ref.get("type") == "ref/prompt":
        prompt = mcp_prompts.PROMPTS_BY_NAME.get(ref.get("name"))
        if prompt is None or variable not in {a.name for a in prompt.arguments}:
            raise McpError(INVALID_PARAMS, "Unknown prompt or argument")
    elif ref.get("type") == "ref/resource":
        template = ref.get("uri")
        known = {r.uri: r for r in mcp_resources.TEMPLATES}
        if template not in known or variable not in known[template].variables():
            raise McpError(INVALID_PARAMS, "Unknown resource template or variable")
    else:
        raise McpError(INVALID_PARAMS, "ref.type must be ref/prompt or ref/resource")
    source = mcp_resources.completion_source(variable, template)
    values: list[str] = []
    if source is not None:
        tool_name, take = source
        status, data = await _read(call, tool_name, {})
        if status < 400:
            values = take(data)
    return {"completion": mcp_resources.rank(values, typed)}


# ── Tasks ────────────────────────────────────────────────────────────────────


async def _task_for(call: Call, params: dict[str, Any]) -> mcp_tasks.TaskRecord:
    if not call.has_tasks:
        raise McpError(
            MISSING_CLIENT_CAPABILITY,
            "Missing required client capability",
            {"requiredCapabilities": {"extensions": {mcp_tasks.EXTENSION: {}}}},
        )
    record = await mcp_tasks.get(params.get("taskId"), call.subject)
    if record is None:
        raise McpError(INVALID_PARAMS, "Unknown task", {"taskId": params.get("taskId")})
    return record


# ── Requests ─────────────────────────────────────────────────────────────────


def _decode_header_value(value: str) -> str | None:
    """A header value with the transport's Base64 sentinel undone."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
    return value


#: The body field each method mirrors into ``Mcp-Name``.
NAME_FIELD = {
    "tools/call": "name",
    "prompts/get": "name",
    "resources/read": "uri",
    "tasks/get": "taskId",
    "tasks/update": "taskId",
    "tasks/cancel": "taskId",
}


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
    if method in NAME_FIELD:
        raw = headers.get("mcp-name")
        if raw is None:
            raise McpError(HEADER_MISMATCH, "Missing Mcp-Name header")
        expected = params.get(NAME_FIELD[method])
        decoded = _decode_header_value(raw)
        if decoded != expected:
            raise McpError(
                HEADER_MISMATCH,
                f"Header mismatch: Mcp-Name '{raw}' does not match body value "
                f"'{expected}'",
            )


def _meta_of(params: dict) -> dict:
    return params.get("_meta") if isinstance(params.get("_meta"), dict) else {}


def _era(
    method: str, params: dict, headers: Mapping[str, str] | None
) -> tuple[bool, str]:
    """``(modern, version)`` for one request, or :class:`McpError`.

    ``headers`` is ``None`` when there is no HTTP layer (a direct call), in
    which case there is nothing to cross-check.
    """
    meta = _meta_of(params)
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
        "capabilities": capabilities(modern=False),
        "serverInfo": server_info(),
        "instructions": INSTRUCTIONS,
    }


def _no_cursor(params: dict) -> None:
    # One page. A cursor can only have come from somewhere else.
    if params.get("cursor") is not None:
        raise McpError(INVALID_PARAMS, "Invalid cursor")


#: Methods only the modern revision has.
_MODERN_ONLY = {"subscriptions/listen", "tasks/get", "tasks/update", "tasks/cancel"}


async def _dispatch(call: Call, method: str, params: dict) -> dict[str, Any]:
    cacheable = {"ttlMs": TOOLS_TTL_MS, "cacheScope": "public"} if call.modern else {}
    if method in _MODERN_ONLY and not call.modern:
        raise McpError(METHOD_NOT_FOUND, f"Method not found: {method}")
    if method == "initialize" and not call.modern:
        return _initialize(params)
    if method == "ping" and not call.modern:
        return {}
    if method == "server/discover":
        return {
            "supportedVersions": list(SUPPORTED_VERSIONS),
            "capabilities": capabilities(modern=True),
            "instructions": INSTRUCTIONS,
            "ttlMs": TOOLS_TTL_MS,
            "cacheScope": "public",
        }
    if method == "tools/list":
        _no_cursor(params)
        return {"tools": [tool.definition() for tool in TOOLS], **cacheable}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            raise McpError(INVALID_PARAMS, "tools/call needs a tool name")
        return await call_tool(
            call.app,
            name,
            params.get("arguments"),
            version=call.version,
            call=call,
            params=params,
        )
    if method == "resources/list":
        _no_cursor(params)
        return {
            "resources": [r.definition() for r in mcp_resources.RESOURCES],
            **cacheable,
        }
    if method == "resources/templates/list":
        _no_cursor(params)
        return {
            "resourceTemplates": [r.definition() for r in mcp_resources.TEMPLATES],
            **cacheable,
        }
    if method == "resources/read":
        result = await read_resource(call, params.get("uri"))
        if not call.modern:
            result.pop("ttlMs", None)
            result.pop("cacheScope", None)
        return result
    if method == "prompts/list":
        _no_cursor(params)
        return {"prompts": [p.definition() for p in mcp_prompts.PROMPTS], **cacheable}
    if method == "prompts/get":
        return await get_prompt(call, params)
    if method == "completion/complete":
        return await complete(call, params)
    if method == "tasks/get":
        return (await _task_for(call, params)).wire()
    if method == "tasks/update":
        await _task_for(call, params)
        # No task here ever asks for input — a destructive call is confirmed
        # before its task exists — so any response is to a key not
        # outstanding, which the extension says to ignore.
        return {}
    if method == "tasks/cancel":
        await mcp_tasks.cancel(await _task_for(call, params))
        return {}
    raise McpError(METHOD_NOT_FOUND, f"Method not found: {method}")


def _wrap(call: Call, method: str, req_id: Any, result: dict[str, Any]) -> dict:
    if call.modern:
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
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error_status(call: Call | None, exc: McpError) -> int:
    modern = call is not None and call.modern
    if modern or _is_modern_error(exc):
        return _MODERN_STATUS.get(exc.code, 400)
    return 200


class Stream:
    """A request answered as an SSE stream: its notifications as they happen,
    then the response. Closing it (the client going away) is cancellation."""

    #: Between two keep-alive comments while nothing else is said.
    KEEPALIVE_SECONDS = 15.0

    def __init__(
        self,
        call: Call,
        req_id: Any,
        method: str,
        run: Callable[[], Awaitable[dict[str, Any]]],
    ) -> None:
        self.call, self.req_id, self.method, self._run = call, req_id, method, run

    async def _final(self) -> dict[str, Any]:
        try:
            result = await self._run()
        except McpError as exc:
            return exc.payload(self.req_id)
        except Exception as exc:  # a stream cannot answer with a 500
            logger.exception("MCP %s failed mid-stream", self.method)
            return McpError(INTERNAL_ERROR, f"Internal error: {exc}").payload(
                self.req_id
            )
        return _wrap(self.call, self.method, self.req_id, result)

    async def messages(self) -> AsyncIterator[dict[str, Any] | None]:
        """Each message to send; ``None`` is a keep-alive."""
        queue: asyncio.Queue = asyncio.Queue()
        self.call.emit = queue.put
        worker = asyncio.ensure_future(self._final())
        try:
            while True:
                getter = asyncio.ensure_future(queue.get())
                done, _ = await asyncio.wait(
                    {getter, worker},
                    timeout=self.KEEPALIVE_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if getter in done:
                    yield getter.result()
                    continue
                getter.cancel()
                if worker in done:
                    while not queue.empty():
                        yield queue.get_nowait()
                    yield worker.result()
                    return
                yield None
        finally:
            worker.cancel()


def _wants_stream(call: Call, method: str, params: dict) -> bool:
    if method == "subscriptions/listen":
        return True
    return method == "tools/call" and call.progress_token is not None


async def handle_message(
    message: Any,
    *,
    headers: Mapping[str, str] | None = None,
    app: Any = None,
    principal: dict[str, Any] | None = None,
    accepts_stream: bool = False,
) -> tuple[int, dict[str, Any] | Stream | None]:
    """Serve one JSON-RPC message: ``(http_status, body)``.

    ``body`` is ``None`` for a notification or a response, which the
    transport acknowledges with ``202`` and nothing else, and a
    :class:`Stream` when the answer is an SSE stream.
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
    call: Call | None = None
    try:
        if req_id is None or not isinstance(method, str):
            raise McpError(INVALID_REQUEST, "Invalid Request")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            raise McpError(INVALID_PARAMS, "params must be an object")
        modern, version = _era(method, params, headers)
        meta = _meta_of(params)
        call = Call(
            app=app,
            version=version,
            modern=modern,
            capabilities=meta.get(META_CAPABILITIES) or {},
            principal=principal,
            progress_token=meta.get("progressToken"),
        )
        if method == "subscriptions/listen":
            if not modern:
                raise McpError(METHOD_NOT_FOUND, f"Method not found: {method}")
            if not accepts_stream:
                raise McpError(
                    INVALID_REQUEST,
                    "subscriptions/listen is answered as a stream; send "
                    "Accept: text/event-stream",
                )
            try:
                accepted = await mcp_listen.accepted_filter(
                    params, subject=call.subject, has_tasks=call.has_tasks
                )
            except mcp_listen.ListenError as exc:
                raise McpError(exc.code, exc.message, exc.data) from None
            listening = call

            async def listen() -> dict[str, Any]:
                return await mcp_listen.run(
                    req_id,
                    accepted,
                    subject=listening.subject,
                    emit=listening.emit,
                    read_resource=lambda uri: _contents(listening, uri),
                )

            return 200, Stream(call, req_id, method, listen)
        if accepts_stream and _wants_stream(call, method, params):
            streaming = call
            return 200, Stream(
                call, req_id, method, lambda: _dispatch(streaming, method, params)
            )
        result = await _dispatch(call, method, params)
    except McpError as exc:
        return _error_status(call, exc), exc.payload(req_id)
    return 200, _wrap(call, method, req_id, result)


async def _contents(call: Call, uri: str) -> Any:
    """What a watched resource holds now; an error reading it is a reading."""
    try:
        return (await read_resource(call, uri))["contents"]
    except McpError as exc:
        return {"error": exc.message, "data": exc.data}


def _is_modern_error(exc: McpError) -> bool:
    """Errors only a modern exchange produces, answered with the modern status
    even when the request never got as far as being recognised as modern."""
    return exc.code in (HEADER_MISMATCH, UNSUPPORTED_PROTOCOL_VERSION) or (
        exc.code == INVALID_PARAMS and "_meta" in exc.message
    )


def _accepts_stream(headers: Mapping[str, str]) -> bool:
    return "text/event-stream" in headers.get("accept", "")


async def handle_http(
    raw: bytes,
    headers: Mapping[str, str],
    app: Any,
    principal: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """Serve one POST body: ``(http_status, body, a Stream, or None)``."""
    lowered = {k.lower(): v for k, v in headers.items()}
    try:
        message = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return 400, McpError(PARSE_ERROR, "Parse error").payload(None)
    if isinstance(message, list):
        # Batches existed in 2025-03-26 only (and a request with no version
        # header is that revision); every later one removed them.
        if (
            lowered.get("mcp-protocol-version", HEADERLESS_VERSION)
            != HEADERLESS_VERSION
            or not message
        ):
            return 400, McpError(
                INVALID_REQUEST, "Batch requests are not supported"
            ).payload(None)
        replies = []
        for item in message:
            _status, reply = await handle_message(
                item, headers=lowered, app=app, principal=principal
            )
            if reply is not None:
                replies.append(reply)
        return (200, replies) if replies else (202, None)
    return await handle_message(
        message,
        headers=lowered,
        app=app,
        principal=principal,
        accepts_stream=_accepts_stream(lowered),
    )


def sse_event(message: dict[str, Any] | None) -> bytes:
    """One SSE event for ``message``; a comment line for a keep-alive."""
    if message is None:
        return b":\n\n"
    return f"event: message\ndata: {json.dumps(message, default=str)}\n\n".encode()
