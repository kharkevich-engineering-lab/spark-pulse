"""Standby replicas serve the UI and hand everything else to the leader (#285).

In HA mode every replica answers the web port, and a load balancer may send a
browser, an MCP client or ``curl`` to any of them. Only the leader holds the
agent hub, so a standby must not answer a route that reaches a node. Two ASGI
middlewares keep that true:

* :class:`LeaderProxy` runs on a **standby** and reverse-proxies the stateful
  surface (``/api``, ``/sse``, ``/mcp``, ``/oauth``, ``/auth`` and the join
  script and bundle under ``/agent``) to the URL the lease row names. It serves
  locally what needs no hub: ``/health``, ``/version``, ``/assets``, the
  ``/.well-known`` metadata and the SPA itself. The client's ``Host``,
  ``Origin``, ``Cookie`` and ``Authorization`` pass through untouched, so
  ``CsrfMiddleware`` and ``AuthMiddleware`` run on the leader exactly as they
  would have had the request arrived there. Streaming is preserved both ways:
  an SSE stream or a Streamable HTTP response is forwarded chunk by chunk and
  closed when the client goes. A leader that is not known, or that this
  process is itself, answers ``503`` with ``Retry-After``; a connection that
  fails answers ``502``.
* :class:`ProxySignature` runs on **every** replica and refuses a request that
  claims to come from a standby unless it proves it.

**The signature** is an HMAC-SHA256 under the cluster key's ``proxy-mac``
HKDF subkey over the method, the path and query, the forwarded scheme, host
and client, the leader it is for (holder id and term), a timestamp, a random nonce and the SHA-256 of the body, carried
in one header
(``X-Spark-Pulse-Proxy: v1.<timestamp>.<nonce>.<mac>``). The leader accepts
it within :data:`SKEW_SECONDS` of its own clock, once per nonce, and
recomputes the body digest from what it received, so a replayed header cannot
carry another body, another path or another method. A request with the header
and no valid proof is refused ``403`` before anything else sees it, and a
signed request is never proxied again, so two replicas that disagree about
who leads cannot bounce a request between them. Once it has verified, the
leader takes the request's scheme, host and client from the signed forwarded
values, so an OIDC ``redirect_uri``, an OAuth issuer and a CSRF check come out
as they would have for a request that arrived directly. A verified request on
a process that is not the leader is answered ``503``, never run.

Real-only: it needs the lease and the cluster key, neither of which exists in
simulation, and appears in neither tools ``__init__`` list.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import hmac
import logging
import secrets
import threading
import time
from typing import Any, Callable, Iterable

import httpx
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from spark_pulse import cluster, mcp_auth

logger = logging.getLogger(__name__)

PROXY_HEADER = "x-spark-pulse-proxy"
#: The signed forwarded string of a hop that names no scheme, host or client.
NO_FORWARDED = "\n\n"
#: The audience of a header signed for nobody in particular (outside HA).
NO_AUDIENCE = ""


def audience_of(holder: str, term: int) -> str:
    """The leader a header is for: its holder id and its term."""
    return f"{holder}|{int(term)}"


VERSION = "v1"
#: How far a signature's timestamp may be from the verifier's clock.
SKEW_SECONDS = 30.0
#: The largest request body a standby will buffer to sign. The proxied surface
#: carries JSON and forms. The biggest upload route is a recipe YAML or a mod
#: stub (``/api/custom-files/...``), kilobytes, read whole into memory by its handler;
#: no route can approach this, so it is a guard rather than a limit anyone meets.
MAX_BODY_BYTES = 64 * 1024 * 1024
#: Paths a standby proxies. Anything else it serves itself.
PROXIED_PREFIXES = ("/api/", "/sse/", "/oauth/", "/auth/", "/agent/")
PROXIED_EXACT = ("/api", "/sse", "/mcp", "/oauth", "/auth", "/agent")

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
        # Recomputed by the client library from the body it is given.
        "content-length",
    }
)


class ProxyRefused(Exception):
    """A signed header that did not verify, and why."""


class WrongRecipient(ProxyRefused):
    """A genuine header signed for a different leader or term."""


def is_proxied_path(path: str) -> bool:
    return path in PROXIED_EXACT or path.startswith(PROXIED_PREFIXES)


# ── The signature ────────────────────────────────────────────────────────────


def _mac(
    key: bytes,
    method: str,
    target: str,
    forwarded: str,
    audience: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    message = "\n".join(
        (
            "spark-pulse-proxy",
            VERSION,
            method.upper(),
            target,
            forwarded,
            audience,
            timestamp,
            nonce,
            hashlib.sha256(body).hexdigest(),
        )
    )
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()


def sign(
    method: str,
    target: str,
    body: bytes,
    *,
    forwarded: str = NO_FORWARDED,
    audience: str = NO_AUDIENCE,
    key: bytes | None = None,
    now: float | None = None,
    nonce: str | None = None,
) -> str:
    """The header value for a request: ``target`` is the path plus any query,
    ``forwarded`` the scheme, host and client the leader will act on."""
    key = key if key is not None else cluster.subkey("proxy-mac")
    timestamp = str(int(time.time() if now is None else now))
    nonce = nonce or secrets.token_hex(16)
    mac = _mac(key, method, target, forwarded, audience, timestamp, nonce, body)
    claimed = audience.encode("utf-8").hex()
    return f"{VERSION}.{timestamp}.{nonce}.{claimed}.{mac}"


class NonceCache:
    """Nonces seen inside the skew window, so a captured header is good once.

    Per process: a replica remembers only what it was sent, which is enough
    because a header is accepted only by the process it was signed for.
    Entries are kept in the order they expire and dropped lazily from the
    front, so a check costs the entries that have just lapsed, not the cache.
    """

    def __init__(self, lifetime: float = 2 * SKEW_SECONDS) -> None:
        self.lifetime = lifetime
        self._seen: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._lock = threading.Lock()

    def first_use(self, nonce: str, now: float) -> bool:
        with self._lock:
            while self._seen:
                oldest = next(iter(self._seen))
                if self._seen[oldest] > now:
                    break
                del self._seen[oldest]
            if nonce in self._seen:
                return False
            self._seen[nonce] = now + self.lifetime
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


_NONCES = NonceCache()


def verify(
    header: str,
    method: str,
    target: str,
    body: bytes,
    *,
    forwarded: str = NO_FORWARDED,
    audience: str = NO_AUDIENCE,
    key: bytes | None = None,
    now: float | None = None,
    nonces: NonceCache | None = None,
) -> None:
    """Raise :class:`ProxyRefused` unless ``header`` signs exactly this request."""
    now = time.time() if now is None else now
    parts = header.split(".")
    if len(parts) != 5 or parts[0] != VERSION:
        raise ProxyRefused("malformed proxy header")
    _, timestamp, nonce, claimed_hex, presented = parts
    try:
        claimed = bytes.fromhex(claimed_hex).decode("utf-8")
    except ValueError:
        raise ProxyRefused("malformed proxy audience") from None
    if not (timestamp.isascii() and timestamp.isdigit() and len(timestamp) <= 12):
        raise ProxyRefused("malformed proxy timestamp")
    stamped = int(timestamp)
    if abs(now - stamped) > SKEW_SECONDS:
        raise ProxyRefused("stale proxy signature")
    key = key if key is not None else cluster.subkey("proxy-mac")
    expected = _mac(key, method, target, forwarded, claimed, timestamp, nonce, body)
    if not hmac.compare_digest(expected, presented):
        raise ProxyRefused("bad proxy signature")
    # Authentic, but for another leader (or another term): the sender's view
    # of who leads is out of date. That is a retry, not a refusal. Checked
    # only after the MAC, so nobody unauthenticated can provoke it, and it
    # spends no nonce.
    if claimed != audience:
        raise WrongRecipient("the signature is for another leader or term")
    # Only a signature that verified may spend a nonce, or anybody could burn
    # the nonces of requests they have not seen.
    if not (nonces or _NONCES).first_use(nonce, now):
        raise ProxyRefused("replayed proxy signature")


# ── Plumbing ─────────────────────────────────────────────────────────────────


def _target(scope: Scope) -> str:
    path = scope.get("raw_path")
    path = path.decode("latin-1") if isinstance(path, bytes) else scope["path"]
    path = path.split("?", 1)[0]
    query = scope.get("query_string") or b""
    return path + ("?" + query.decode("latin-1") if query else "")


class BodyTooLarge(Exception):
    """The request body is over :data:`MAX_BODY_BYTES`."""


class ClientGone(Exception):
    """The client disconnected before it finished sending."""


async def _read_body(receive: Receive) -> bytes:
    """The whole request body. Raises :class:`BodyTooLarge` or
    :class:`ClientGone`: they are different answers, the first a refusal and
    the second nobody to answer."""
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ClientGone()
        chunks.append(message.get("body", b""))
        size += len(chunks[-1])
        if size > MAX_BODY_BYTES:
            raise BodyTooLarge()
        if not message.get("more_body"):
            return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return replay


def _header(scope: Scope, name: str) -> str | None:
    wanted = name.encode("latin-1")
    for key, value in scope.get("headers", ()):
        if key == wanted:
            return value.decode("latin-1")
    return None


#: How long the leader may take to start answering. Once its headers are in a
#: stream may run for hours (SSE), so the body read has no timeout.
UPSTREAM_HEADER_SECONDS = 30.0

FORWARDED_PROTO = "x-forwarded-proto"
FORWARDED_HOST = "x-forwarded-host"
FORWARDED_FOR = "x-forwarded-for"


def forwarded_of(scope: Scope) -> str:
    """The scheme, host and client a hop claims, as one signed string."""
    return "\n".join(
        _header(scope, name) or ""
        for name in (FORWARDED_PROTO, FORWARDED_HOST, FORWARDED_FOR)
    )


def _adopt_forwarded(scope: Scope) -> None:
    """Act on the signed forwarded values, as a direct request would have."""
    proto = (_header(scope, FORWARDED_PROTO) or "").lower()
    host = _header(scope, FORWARDED_HOST)
    client = _header(scope, FORWARDED_FOR)
    if proto in ("http", "https"):
        scope["scheme"] = proto
    if client:
        scope["client"] = (client, 0)
    if host:
        scope["headers"] = [(k, v) for k, v in scope["headers"] if k != b"host"] + [
            (b"host", host.encode("latin-1"))
        ]


class ProxySignature:
    """Refuse a request that carries the proxy header without proving it, and
    run a proven one as the request the client made."""

    def __init__(self, app: ASGIApp, *, lease: Callable[[], Any] | None = None) -> None:
        self.app = app
        self._lease = lease or _current_lease

    def _audience(self) -> str:
        """Who a header must have been signed *for*: this process, as the
        leader it is, at its term. Outside HA there is no one to name."""
        lease = self._lease()
        if lease is None or not getattr(lease, "ha", False):
            return NO_AUDIENCE
        return audience_of(lease.holder, lease.term)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header = _header(scope, PROXY_HEADER)
        if header is None:
            await self.app(scope, receive, send)
            return
        refusal: str | None = None
        body = b""
        try:
            body = await _read_body(receive)
        except ClientGone:
            logger.debug("a proxied client left before sending its body")
            return
        except BodyTooLarge:
            refusal = "proxied body too large"
        else:
            try:
                verify(
                    header,
                    scope["method"],
                    _target(scope),
                    body,
                    forwarded=forwarded_of(scope),
                    audience=self._audience(),
                )
            except WrongRecipient as exc:
                logger.info("a proxied request was signed for another leader: %s", exc)
                await _unavailable(scope, receive, send, str(exc))
                return
            except ProxyRefused as exc:
                refusal = str(exc)
            except cluster.ClusterKeyError as exc:
                # No cluster key: this process cannot be anybody's leader.
                refusal = f"no cluster key: {exc}"
        if refusal is not None:
            logger.warning("refused a proxied request: %s", refusal)
            await JSONResponse({"detail": refusal}, status_code=403)(
                scope, receive, send
            )
            return
        lease = self._lease()
        if lease is not None and getattr(lease, "ha", False) and not lease.is_leader():
            # The sender's view of who leads is out of date. Running it here
            # would act as a leader that is not one.
            await _unavailable(scope, receive, send, "this replica is not the leader")
            return
        scope.setdefault("state", {})["via_replica"] = True
        _adopt_forwarded(scope)
        await self.app(scope, _replay(body, receive), send)


Client = Callable[[], httpx.AsyncClient]

_SHARED: httpx.AsyncClient | None = None


def shared_client() -> httpx.AsyncClient:
    """The one connection pool a standby's hops share, made on first use."""
    global _SHARED
    if _SHARED is None or _SHARED.is_closed:
        _SHARED = httpx.AsyncClient(
            timeout=httpx.Timeout(10.0, read=None, write=60.0, pool=10.0),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=200),
        )
    return _SHARED


async def close_shared_client() -> None:
    """Close the pool at shutdown, so no connection outlives the lifespan."""
    global _SHARED
    client, _SHARED = _SHARED, None
    if client is not None:
        await client.aclose()


class LeaderProxy:
    """On a standby, send the stateful surface to the leader."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        client: Client | None = None,
        lease: Callable[[], Any] | None = None,
    ) -> None:
        self.app = app
        self._client_factory = client
        self._lease = lease or _current_lease

    def _http(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        return shared_client()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_proxied_path(scope["path"]):
            await self.app(scope, receive, send)
            return
        lease = self._lease()
        if lease is None or not getattr(lease, "ha", False) or lease.is_leader():
            await self.app(scope, receive, send)
            return
        headers = scope.get("headers", ())
        if (
            _header(scope, PROXY_HEADER) is not None
            or scope.get("state", {}).get("via_replica")
            or mcp_auth.is_internal(_Headers(headers))
        ):
            # Already one hop in, or this process's own in-process call: never
            # a second hop.
            await self.app(scope, receive, send)
            return
        await self._forward(lease, scope, receive, send)

    async def _forward(self, lease: Any, scope: Scope, receive: Receive, send: Send):
        hint = lease.leader_hint()
        url = (hint.get("leader") or "").rstrip("/")
        if not url or hint.get("holder") == getattr(lease, "holder", None):
            await _unavailable(
                scope, receive, send, "no leader is known yet; retry shortly"
            )
            return
        try:
            body = await _read_body(receive)
        except ClientGone:
            logger.debug("a client left before sending its body")
            return
        except BodyTooLarge:
            await JSONResponse({"detail": "request body too large"}, status_code=413)(
                scope, receive, send
            )
            return
        # What this replica understood the request to be (after its own proxy
        # headers were applied): the scheme, the host the client asked for and
        # the client. Signed, so the leader may act on them.
        out = _outbound_headers(scope)
        client_ip = (scope.get("client") or ("", 0))[0] or ""
        forwarded = {
            FORWARDED_PROTO: scope.get("scheme", "http"),
            FORWARDED_HOST: _header(scope, "host") or "",
            FORWARDED_FOR: client_ip,
        }
        out.extend((k, v) for k, v in forwarded.items() if v)
        http = self._http()
        request = http.build_request(
            scope["method"], url + _target(scope), headers=out, content=body
        )
        # Sign what will be sent, not what was received: the client library
        # may have rewritten the path or the query (encoding, dot segments),
        # and the leader verifies the bytes it gets.
        try:
            request.headers[PROXY_HEADER] = sign(
                scope["method"],
                request.url.raw_path.decode("ascii"),
                body,
                forwarded="\n".join(forwarded.values()),
                audience=audience_of(hint.get("holder") or "", hint.get("term") or 0),
            )
        except cluster.ClusterKeyError as exc:
            await _unavailable(
                scope, receive, send, f"cannot sign for the leader: {exc}"
            )
            return
        watch = _ClientWatch(receive)
        sending = asyncio.ensure_future(http.send(request, stream=True))
        try:
            await asyncio.wait(
                {sending, watch.left},
                timeout=UPSTREAM_HEADER_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not sending.done():
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
                if watch.gone.is_set():
                    return  # nobody left to answer
                logger.warning("the leader at %s did not start answering", url)
                await _unavailable(
                    scope, receive, send, "the leader did not answer in time"
                )
                return
            try:
                response = sending.result()
            except httpx.HTTPError as exc:
                logger.warning("the leader at %s did not answer: %s", url, exc)
                await JSONResponse(
                    {
                        "detail": "the leader did not answer",
                        "leader": url,
                        "term": hint.get("term"),
                    },
                    status_code=502,
                    headers={"Retry-After": "3"},
                )(scope, receive, send)
                return
            await _relay(response, send, watch)
        finally:
            await watch.stop()


class _Headers:
    """The ``.get`` the MCP internal-token check reads, over ASGI header pairs."""

    def __init__(self, pairs: Iterable[tuple[bytes, bytes]]) -> None:
        self._pairs = {
            k.decode("latin-1").lower(): v.decode("latin-1") for k, v in pairs
        }

    def get(self, name: str) -> str | None:
        return self._pairs.get(name.lower())


def _current_lease() -> Any:
    from spark_pulse.tools import leadership

    return leadership.current()


def _outbound_headers(scope: Scope) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for key, value in scope.get("headers", ()):
        name = key.decode("latin-1").lower()
        if name in _HOP_BY_HOP or name == PROXY_HEADER:
            continue
        # A client cannot name who it is to the leader: only this hop does.
        if name.startswith("x-forwarded-") or name in (
            mcp_auth.INTERNAL_HEADER,
            mcp_auth.PRINCIPAL_HEADER,
        ):
            continue
        out.append((name, value.decode("latin-1")))
    return out


async def _unavailable(scope: Scope, receive: Receive, send: Send, detail: str) -> None:
    await JSONResponse(
        {"detail": detail},
        status_code=503,
        headers={"Retry-After": "3"},
    )(scope, receive, send)


class _ClientWatch:
    """Notices the client leaving, from the moment it is created."""

    def __init__(self, receive: Receive) -> None:
        self.gone = asyncio.Event()
        self._receive = receive
        self._watcher = asyncio.ensure_future(self._watch())
        self.left = asyncio.ensure_future(self.gone.wait())

    async def _watch(self) -> None:
        while True:
            message = await self._receive()
            if message["type"] == "http.disconnect":
                self.gone.set()
                return

    async def stop(self) -> None:
        for task in (self._watcher, self.left):
            if not task.done():
                task.cancel()
        await asyncio.gather(self._watcher, self.left, return_exceptions=True)


async def _relay(response: httpx.Response, send: Send, watch: _ClientWatch) -> None:
    """Stream ``response`` to the client until it ends or the client leaves."""
    started = False
    next_chunk: asyncio.Future | None = None
    try:
        headers = [
            (k, v)
            for k, v in response.headers.raw
            if k.decode("latin-1").lower() not in _HOP_BY_HOP - {"content-length"}
        ]
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": headers,
            }
        )
        started = True
        stream = response.aiter_raw()
        while True:
            next_chunk = asyncio.ensure_future(stream.__anext__())
            done, _ = await asyncio.wait(
                {next_chunk, watch.left},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if next_chunk not in done:
                return
            try:
                chunk = next_chunk.result()
            except StopAsyncIteration:
                break
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    except httpx.HTTPError as exc:
        # The leader went mid-stream: end it; an EventSource reconnects and
        # lands on whoever leads next.
        logger.info("the leader's stream ended early: %s", exc)
        if started:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
    finally:
        if next_chunk is not None:
            if not next_chunk.done():
                next_chunk.cancel()
            # Consume what ended so nothing is reported as never retrieved.
            await asyncio.gather(next_chunk, return_exceptions=True)
        await response.aclose()


__all__ = [
    "LeaderProxy",
    "NonceCache",
    "audience_of",
    "PROXY_HEADER",
    "close_shared_client",
    "forwarded_of",
    "shared_client",
    "ProxyRefused",
    "WrongRecipient",
    "ProxySignature",
    "SKEW_SECONDS",
    "is_proxied_path",
    "sign",
    "verify",
]
