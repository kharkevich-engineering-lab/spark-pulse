"""OAuth 2.1 for the MCP endpoint, when authentication is on.

The MCP authorization specification (2025-06-18 onwards, and 2026-07-28)
makes an HTTP MCP server an OAuth 2.1 *resource server*: it publishes
Protected Resource Metadata (RFC 9728) naming its authorization server,
answers ``401`` with a ``WWW-Authenticate`` challenge pointing at that
metadata, and accepts only access tokens issued *for it* (RFC 8707).

Spark Pulse is also the **authorization server**, and delegates the sign-in
itself to the OIDC provider the UI already uses. That is the only shape that
works with any provider: pointing MCP clients straight at the provider would
need every provider to support the client registration MCP clients use and
to mint tokens whose audience is this endpoint, and few do. So a client is
sent here, the operator signs in exactly as they do for the UI, approves the
client on a consent page, and the client gets a token this server issued and
can validate itself.

What it implements:

* **Discovery** — ``/.well-known/oauth-protected-resource[/mcp]`` (RFC 9728)
  and ``/.well-known/oauth-authorization-server`` (RFC 8414).
* **Client registration** — Client ID Metadata Documents, where the client id
  is an HTTPS URL serving the client's metadata (the spec's preferred way),
  and Dynamic Client Registration (RFC 7591), which the spec keeps for
  compatibility and today's clients still use.
* **Authorization code with PKCE** — S256 only, as OAuth 2.1 requires; the
  ``resource`` parameter binds the code and its tokens to this endpoint; the
  redirect carries ``iss`` (RFC 9207).
* **Tokens** — opaque bearer tokens, an hour for access and thirty days for
  refresh, refresh tokens rotated with replay detection (``oauth_store``);
  revocation (RFC 7009).

With authentication off none of this is mounted in effect — every route here
answers 404 — and ``/mcp`` is open, as the rest of the API is.
"""

from __future__ import annotations

import base64
import hashlib
import re
import json
import html
import ipaddress
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from spark_pulse import mcp_auth, oauth_store, sessions, signin_policy
from spark_pulse.rate_limit import SlidingWindow
from spark_pulse.config import config

from spark_pulse.tools.redaction import failure_line

logger = logging.getLogger(__name__)

router = APIRouter(tags=["oauth"])

#: The one scope: use the MCP tools as the signed-in operator.
SCOPE = "mcp"
SCOPES_SUPPORTED = [SCOPE]

#: Registered clients past this many are refused: registration is open to
#: anybody who can reach the port, so it needs a bound.
MAX_REGISTERED_CLIENTS = 1000
#: A registered client nobody holds a live token for is forgotten after this
#: (an abandoned registration, a disconnected client, a script filling the
#: table). The bridge registers afresh at each sign-in, so nothing relies on
#: an old registration surviving.
UNUSED_CLIENT_SECONDS = 24 * 3600
#: What one registration may carry.
MAX_REGISTRATION_BYTES = 16 * 1024
MAX_REDIRECT_URIS = 10
MAX_REDIRECT_URI_LENGTH = 2000
#: A metadata document larger than this is not one.
MAX_METADATA_BYTES = 64 * 1024
#: How long an authorization request waits on the consent page.
PENDING_SECONDS = 600
#: Consent requests one address may start a minute.
AUTHORIZE_PER_MINUTE = 30
authorize_limiter = SlidingWindow(AUTHORIZE_PER_MINUTE, 60.0)

_AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")
_FORBIDDEN_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob"}
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}

# ── Where this server is ─────────────────────────────────────────────────────


def base_url(request: Request) -> str:
    """This server's origin: ``external_url`` when stated, else the request's.

    Behind a TLS-terminating proxy the request says ``http``; set
    ``external_url`` so the issuer and the resource are the URLs clients use.
    """
    external = config.external_url
    if external:
        return external
    url = request.url
    return f"{url.scheme}://{url.netloc}"


def resource_url(request: Request) -> str:
    """The MCP endpoint's canonical URI — what a token's audience must be."""
    return base_url(request) + mcp_auth.mcp_path()


def resource_metadata_url(request: Request) -> str:
    return (
        base_url(request)
        + "/.well-known/oauth-protected-resource"
        + mcp_auth.mcp_path()
    )


def challenge(request: Request, error: str | None = None) -> str:
    """The ``WWW-Authenticate`` value a ``401`` from ``/mcp`` carries."""
    parts = [
        f'resource_metadata="{resource_metadata_url(request)}"',
        f'scope="{SCOPE}"',
    ]
    if error:
        parts.append(f'error="{error}"')
    return "Bearer " + ", ".join(parts)


def _same_resource(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def bearer_principal(request: Request) -> dict[str, Any] | None:
    """Who a bearer access token on this request is, if it is one of ours.

    Valid, unexpired, unrevoked, and issued for *this* endpoint — a token
    minted for another resource is refused even though this server issued it.
    """
    scheme, _, value = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    grant = oauth_store.access_token(value.strip())
    if grant is None or not _same_resource(grant["resource"], resource_url(request)):
        return None
    if not signin_policy.allowed(grant["user"]):
        return None
    return {**grant["user"], "oauth_client": grant["client_id"]}


def _enabled() -> None:
    if not config.auth_enabled or not config.mcp_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


# ── Discovery ────────────────────────────────────────────────────────────────


def _protected_resource(request: Request) -> dict[str, Any]:
    _enabled()
    return {
        "resource": resource_url(request),
        "authorization_servers": [base_url(request)],
        "scopes_supported": SCOPES_SUPPORTED,
        "bearer_methods_supported": ["header"],
        "resource_name": "Spark Pulse MCP",
        "resource_documentation": (
            "https://spark-pulse.kharkevich.com/docs/reference/mcp/"
        ),
    }


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
def protected_resource(request: Request) -> dict[str, Any]:
    return _protected_resource(request)


@router.get(
    "/.well-known/oauth-protected-resource/{path:path}", include_in_schema=False
)
def protected_resource_for_path(request: Request, path: str) -> dict[str, Any]:
    if "/" + path.strip("/") != mcp_auth.mcp_path():
        raise HTTPException(status_code=404, detail="Not Found")
    return _protected_resource(request)


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
def authorization_server(request: Request) -> dict[str, Any]:
    _enabled()
    base = base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": SCOPES_SUPPORTED,
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": list(_AUTH_METHODS),
        "revocation_endpoint_auth_methods_supported": list(_AUTH_METHODS),
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


# ── Client registration ──────────────────────────────────────────────────────


def redirect_uri_acceptable(uri: str) -> bool:
    """Whether a client may register ``uri`` as a redirect target.

    HTTPS anywhere, HTTP only to the loopback (a native app's local listener,
    RFC 8252), or a private-use scheme (``com.example.app:/cb``) — never a
    scheme a browser would execute.
    """
    parts = urlsplit(uri)
    if not parts.scheme or parts.fragment:
        return False
    scheme = parts.scheme.lower()
    if scheme == "https":
        return bool(parts.netloc)
    if scheme == "http":
        return (parts.hostname or "") in _LOOPBACK_HOSTS
    return scheme not in _FORBIDDEN_SCHEMES


def redirect_uri_matches(registered: list[str], uri: str) -> bool:
    """Exact match — except that a loopback redirect may use any port, since
    a native app's listener gets whatever port is free (RFC 8252 §7.3)."""
    if uri in registered:
        return True
    parts = urlsplit(uri)
    if parts.scheme != "http" or (parts.hostname or "") not in _LOOPBACK_HOSTS:
        return False
    for candidate in registered:
        other = urlsplit(candidate)
        if (
            other.scheme == "http"
            and other.hostname == parts.hostname
            and other.path == parts.path
            and other.query == parts.query
        ):
            return True
    return False


def _registration_error(description: str, error: str = "invalid_client_metadata"):
    return JSONResponse(
        {"error": error, "error_description": description}, status_code=400
    )


@router.post("/oauth/register", include_in_schema=False)
async def register(request: Request):
    """Dynamic Client Registration (RFC 7591)."""
    _enabled()
    raw = await request.body()
    if len(raw) > MAX_REGISTRATION_BYTES:
        return _registration_error("the registration is too large")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _registration_error("the body must be JSON")
    if not isinstance(body, dict):
        return _registration_error("the body must be a JSON object")
    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not 1 <= len(redirect_uris) <= MAX_REDIRECT_URIS
        or not all(
            isinstance(u, str) and len(u) <= MAX_REDIRECT_URI_LENGTH
            for u in redirect_uris
        )
    ):
        return _registration_error(
            f"redirect_uris must be a list of 1 to {MAX_REDIRECT_URIS} URIs",
            "invalid_redirect_uri",
        )
    bad = [u for u in redirect_uris if not redirect_uri_acceptable(u)]
    if bad:
        return _registration_error(
            f"redirect URI not allowed: {bad[0]}", "invalid_redirect_uri"
        )
    method = body.get("token_endpoint_auth_method") or "none"
    if method not in _AUTH_METHODS:
        return _registration_error(
            f"token_endpoint_auth_method must be one of {', '.join(_AUTH_METHODS)}"
        )
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if not set(grant_types) <= {"authorization_code", "refresh_token"}:
        return _registration_error("only authorization_code and refresh_token grants")
    response_types = body.get("response_types") or ["code"]
    if set(response_types) != {"code"}:
        return _registration_error("only the code response type")
    scope = body.get("scope") or SCOPE
    if not set(str(scope).split()) <= set(SCOPES_SUPPORTED):
        return _registration_error(f"scope must be {SCOPE}")

    await run_in_threadpool(
        oauth_store.forget_unused_clients, time.time() - UNUSED_CLIENT_SECONDS
    )
    count = await run_in_threadpool(_registered_count)
    if count >= MAX_REGISTERED_CLIENTS:
        return _registration_error(
            "too many registered clients; revoke unused ones first", "invalid_request"
        )

    client_id = "sp-" + secrets.token_urlsafe(18)
    secret = oauth_store.new_secret() if method != "none" else None
    name = str(body.get("client_name") or "")[:200]
    await run_in_threadpool(
        lambda: oauth_store.save_client(
            client_id=client_id,
            kind="registered",
            client_name=name,
            redirect_uris=redirect_uris,
            token_endpoint_auth_method=method,
            client_secret=secret,
            metadata={k: body[k] for k in ("client_uri", "logo_uri") if k in body},
        )
    )
    answer: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "client_name": name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": grant_types,
        "response_types": ["code"],
        "scope": SCOPE,
    }
    if secret:
        answer["client_secret"] = secret
        answer["client_secret_expires_at"] = 0
    return JSONResponse(answer, status_code=201, headers={"Cache-Control": "no-store"})


def _registered_count() -> int:
    from sqlalchemy import func, select

    from spark_pulse.db import session_scope

    with session_scope() as db:
        return int(
            db.execute(
                select(func.count())
                .select_from(oauth_store.OAuthClient)
                .where(oauth_store.OAuthClient.kind == "registered")
            ).scalar()
            or 0
        )


def _is_metadata_client_id(client_id: str) -> bool:
    parts = urlsplit(client_id)
    return (
        parts.scheme == "https" and bool(parts.netloc) and parts.path not in ("", "/")
    )


def _host_is_private(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return host.lower() in ("localhost",) or host.lower().endswith(".localhost")
    return not address.is_global


async def fetch_metadata_document(url: str) -> dict[str, Any]:
    """A Client ID Metadata Document, fetched and checked. Raises ValueError.

    Only fetched for an operator who is already signed in, over HTTPS, without
    following redirects, to a host that is not a literal private address, and
    no bigger than ``MAX_METADATA_BYTES``.
    """
    host = urlsplit(url).hostname or ""
    if _host_is_private(host):
        raise ValueError("a client metadata document cannot be on a private address")
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
        response = await client.get(url, headers={"Accept": "application/json"})
    if response.status_code != 200:
        raise ValueError(
            f"the client metadata document answered {response.status_code}"
        )
    if len(response.content) > MAX_METADATA_BYTES:
        raise ValueError("the client metadata document is too large")
    try:
        document = response.json()
    except ValueError:
        raise ValueError("the client metadata document is not JSON") from None
    if not isinstance(document, dict) or document.get("client_id") != url:
        raise ValueError("the client metadata document does not name itself")
    uris = document.get("redirect_uris")
    if (
        not isinstance(uris, list)
        or not uris
        or not all(isinstance(u, str) for u in uris)
    ):
        raise ValueError("the client metadata document has no redirect_uris")
    if not all(redirect_uri_acceptable(u) for u in uris):
        raise ValueError(
            "the client metadata document names a redirect URI not allowed"
        )
    method = document.get("token_endpoint_auth_method") or "none"
    if method != "none":
        raise ValueError("only public clients may identify by metadata document")
    return document


async def resolve_client(client_id: str) -> dict[str, Any]:
    """The client behind ``client_id``. Raises ValueError naming why not."""
    if _is_metadata_client_id(client_id):
        document = await fetch_metadata_document(client_id)
        return await run_in_threadpool(
            lambda: oauth_store.save_client(
                client_id=client_id,
                kind="metadata",
                client_name=str(document.get("client_name") or "")[:200],
                redirect_uris=document["redirect_uris"],
                metadata={
                    k: document[k] for k in ("client_uri", "logo_uri") if k in document
                },
            )
        )
    client = await run_in_threadpool(oauth_store.get_client, client_id)
    if client is None:
        raise ValueError("unknown client_id; register first")
    return client


# ── Authorization ────────────────────────────────────────────────────────────


def _with_query(uri: str, params: dict[str, str]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + list(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _error_page(
    message: str, status: int = 400, retry_after: int | None = None
) -> HTMLResponse:
    page = _page(
        "Cannot connect this client",
        f"<p>{html.escape(message)}</p>",
        status=status,
    )
    if retry_after is not None:
        page.headers["Retry-After"] = str(retry_after)
    return page


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    document = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · Spark Pulse</title>
<style>
body{{font:15px/1.5 system-ui,sans-serif;background:#0f1115;color:#e6e8eb;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
main{{max-width:460px;padding:32px;background:#171a21;border:1px solid #2a2f3a;
border-radius:10px}}
h1{{font-size:20px;margin:0 0 12px}} p{{color:#aab1bd}} code{{color:#e6e8eb}}
.actions{{display:flex;gap:12px;margin-top:24px}}
button{{flex:1;font:inherit;padding:10px;border-radius:6px;border:1px solid #2a2f3a;
background:#20242d;color:#e6e8eb;cursor:pointer}}
button.primary{{background:#3b82f6;border-color:#3b82f6;color:#fff}}
</style></head><body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    return HTMLResponse(
        document,
        status_code=status,
        headers={
            # A consent page that can be framed can be clickjacked.
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


async def _session(request: Request) -> tuple[str, dict[str, Any]] | None:
    token = request.cookies.get("token")
    if not token:
        return None
    stored = await run_in_threadpool(sessions.get, token)
    if not stored:
        return None
    return token, stored.get("user") or {}


@router.get("/oauth/authorize", include_in_schema=False)
async def authorize(request: Request):
    """Sign the operator in, then ask them whether this client may connect."""
    _enabled()
    params = dict(request.query_params)
    client_id = params.get("client_id", "")
    redirect_uri = params.get("redirect_uri", "")
    if not client_id or not redirect_uri:
        return _error_page("The request names no client_id or no redirect_uri.")

    session = await _session(request)
    if session is None:
        target = request.url.path + "?" + request.url.query
        return RedirectResponse(f"/auth/login?{urlencode({'next': target})}", 302)
    session_token, user = session
    if not signin_policy.allowed(user):
        return _error_page(
            "This account is not permitted to connect clients (auth_allow).", status=403
        )

    try:
        client = await resolve_client(client_id)
    except (ValueError, httpx.HTTPError) as exc:
        return _error_page(f"This client cannot be identified: {failure_line(exc)}")
    # Until the redirect URI is known to be the client's, an error goes to the
    # page, never to the URI: redirecting to an unchecked target is how an
    # authorization server becomes an open redirector.
    if not redirect_uri_matches(client["redirect_uris"], redirect_uri):
        return _error_page("The redirect_uri is not one this client registered.")

    issuer = base_url(request)
    state = params.get("state")

    def fail(error: str, description: str) -> RedirectResponse:
        answer = {"error": error, "error_description": description, "iss": issuer}
        if state is not None:
            answer["state"] = state
        return RedirectResponse(_with_query(redirect_uri, answer), 302)

    if params.get("response_type") != "code":
        return fail("unsupported_response_type", "only response_type=code")
    challenge_value = params.get("code_challenge", "")
    if (
        not _S256_CHALLENGE.fullmatch(challenge_value)
        or params.get("code_challenge_method") != "S256"
    ):
        return fail(
            "invalid_request", "PKCE with code_challenge_method=S256 is required"
        )
    scope = params.get("scope") or SCOPE
    if not set(scope.split()) <= set(SCOPES_SUPPORTED):
        return fail("invalid_scope", f"the only scope is {SCOPE}")
    resource = params.get("resource") or resource_url(request)
    if not _same_resource(resource, resource_url(request)):
        return fail("invalid_target", f"the resource must be {resource_url(request)}")

    request_id = secrets.token_urlsafe(24)
    wait = authorize_limiter.hit(request.client.host if request.client else "")
    if wait is not None:
        return _error_page(
            "Too many requests. Wait a moment and try again.",
            status=429,
            retry_after=wait,
        )
    try:
        await run_in_threadpool(
            oauth_store.put_pending,
            request_id,
            session_token,
            {
                "client_id": client["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": challenge_value,
                "scope": scope,
                "resource": resource_url(request),
                "state": state,
                "user": user,
                "issuer": issuer,
            },
            PENDING_SECONDS,
        )
    except oauth_store.PendingFull:
        return _error_page(
            "Too many connections are waiting. Try again in a moment.",
            status=429,
            retry_after=5,
        )
    name = client.get("client_name") or client["client_id"]
    who = user.get("email") or user.get("name") or user.get("sub") or "you"
    target = urlsplit(redirect_uri)
    destination = target.netloc or target.scheme
    # A metadata-document client is vouched for by the host serving its
    # document, and anybody can publish one naming any client and a localhost
    # redirect — so that host is shown, and a localhost-only redirect is
    # called out, as the spec's security considerations ask.
    vouched = ""
    if client.get("kind") == "metadata":
        vouched = (
            f"<p>Identified by <code>{html.escape(urlsplit(client['client_id']).netloc)}"
            "</code>.</p>"
        )
        if (target.hostname or "") in _LOOPBACK_HOSTS:
            vouched += (
                "<p><strong>It returns to this computer, not to its own site.</strong> "
                "Any program can claim that name; approve only if you just started "
                "the connection yourself.</p>"
            )
    body = f"""
<p><strong>{html.escape(name)}</strong> wants to use Spark Pulse's MCP tools as
<strong>{html.escape(str(who))}</strong>: read the cluster, start and stop runs,
download models, and change settings.</p>
{vouched}
<p>It will be sent back to <code>{html.escape(destination)}</code>. Allow it only if
you started this from that client.</p>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="request_id" value="{html.escape(request_id)}">
<div class="actions">
<button type="submit" name="decision" value="deny">Deny</button>
<button type="submit" name="decision" value="allow" class="primary">Allow</button>
</div></form>"""
    return _page("Connect an MCP client", body)


@router.post("/oauth/authorize", include_in_schema=False)
async def authorize_decision(request: Request):
    """The consent page's answer. Same-origin only (``CsrfMiddleware``), bound
    to the session that saw the page, and good once."""
    _enabled()
    form = await request.form()
    request_id = str(form.get("request_id") or "")
    entry = await run_in_threadpool(oauth_store.take_pending, request_id)
    session = await _session(request)
    if (
        entry is None
        or session is None
        or not secrets.compare_digest(oauth_store.digest(session[0]), entry[0])
    ):
        return _error_page("This approval has expired. Start again from the client.")
    pending = entry[1]
    if not signin_policy.allowed(pending["user"]):
        return _error_page(
            "This account is not permitted to connect clients (auth_allow).", status=403
        )
    answer: dict[str, str] = {"iss": pending["issuer"]}
    if pending["state"] is not None:
        answer["state"] = pending["state"]
    if form.get("decision") != "allow":
        answer.update(error="access_denied", error_description="the operator declined")
        return RedirectResponse(_with_query(pending["redirect_uri"], answer), 302)
    code = await run_in_threadpool(
        lambda: oauth_store.issue_code(
            client_id=pending["client_id"],
            redirect_uri=pending["redirect_uri"],
            code_challenge=pending["code_challenge"],
            scope=pending["scope"],
            resource=pending["resource"],
            user=pending["user"],
        )
    )
    logger.info(
        "OAuth: %s approved for %s", pending["client_id"], pending["user"].get("sub")
    )
    answer["code"] = code
    return RedirectResponse(_with_query(pending["redirect_uri"], answer), 302)


# ── Tokens ───────────────────────────────────────────────────────────────────


def _token_error(error: str, description: str, status: int = 400) -> JSONResponse:
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if status == 401:
        headers["WWW-Authenticate"] = 'Basic realm="spark-pulse"'
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers=headers,
    )


#: An S256 challenge: the base64url SHA-256 of the verifier, unpadded.
_S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
#: RFC 7636's verifier alphabet and length.
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")


def pkce_matches(verifier: str, challenge_value: str) -> bool:
    if not _VERIFIER.fullmatch(verifier) or not _S256_CHALLENGE.fullmatch(
        challenge_value
    ):
        return False
    computed = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return secrets.compare_digest(computed, challenge_value)


async def _authenticate_client(
    request: Request, form: dict[str, str]
) -> tuple[str | None, str | None]:
    """``(client_id, error)`` for a token or revocation request."""
    client_id = form.get("client_id") or ""
    secret = form.get("client_secret")
    scheme, _, credentials = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "basic" and credentials:
        try:
            decoded = base64.b64decode(credentials).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None, "malformed Basic credentials"
        basic_id, _, basic_secret = decoded.partition(":")
        client_id, secret = unquote(basic_id), unquote(basic_secret)
    if not client_id:
        return None, "client_id is required"
    client = await run_in_threadpool(oauth_store.get_client, client_id)
    if client is None:
        return None, "unknown client"
    if client["token_endpoint_auth_method"] != "none":
        if not secret or not await run_in_threadpool(
            oauth_store.client_secret_matches, client_id, secret
        ):
            return None, "client authentication failed"
    return client_id, None


def _token_response(tokens: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        {
            "access_token": tokens["access_token"],
            "token_type": "Bearer",
            "expires_in": tokens["expires_in"],
            "refresh_token": tokens["refresh_token"],
            "scope": tokens["scope"],
        },
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.post("/oauth/token", include_in_schema=False)
async def token(request: Request):
    _enabled()
    form = {k: str(v) for k, v in (await request.form()).items()}
    client_id, problem = await _authenticate_client(request, form)
    if problem:
        return _token_error("invalid_client", problem, 401)
    grant_type = form.get("grant_type")
    resource = form.get("resource")
    if resource and not _same_resource(resource, resource_url(request)):
        return _token_error(
            "invalid_target", f"the resource must be {resource_url(request)}"
        )

    if grant_type == "authorization_code":
        grant = await run_in_threadpool(oauth_store.redeem_code, form.get("code", ""))
        if grant is None:
            return _token_error("invalid_grant", "the code is unknown, used or expired")
        if grant["client_id"] != client_id:
            return _token_error(
                "invalid_grant", "the code was issued to another client"
            )
        if grant["redirect_uri"] != form.get("redirect_uri"):
            return _token_error(
                "invalid_grant", "redirect_uri does not match the request"
            )
        if not pkce_matches(form.get("code_verifier", ""), grant["code_challenge"]):
            return _token_error("invalid_grant", "the code_verifier does not match")
        tokens = await run_in_threadpool(
            lambda: oauth_store.issue_tokens(
                client_id=client_id,
                scope=grant["scope"],
                resource=grant["resource"],
                user=grant["user"],
            )
        )
        return _token_response(tokens)

    if grant_type == "refresh_token":
        rotated = await run_in_threadpool(
            oauth_store.rotate_refresh, form.get("refresh_token", ""), client_id
        )
        if isinstance(rotated, str):
            return _token_error("invalid_grant", rotated)
        return _token_response(rotated)

    return _token_error(
        "unsupported_grant_type", "authorization_code and refresh_token only"
    )


@router.post("/oauth/revoke", include_in_schema=False)
async def revoke(request: Request):
    """RFC 7009: always 200 for an authenticated client, known token or not."""
    _enabled()
    form = {k: str(v) for k, v in (await request.form()).items()}
    _client_id, problem = await _authenticate_client(request, form)
    if problem:
        return _token_error("invalid_client", problem, 401)
    if form.get("token"):
        await run_in_threadpool(oauth_store.revoke_token, form["token"])
    return Response(status_code=200)


# ── What the operator manages ────────────────────────────────────────────────


@router.get("/api/oauth/grants")
def list_grants() -> dict[str, Any]:
    """The MCP clients that hold a live grant, for Settings → Access."""
    return {"enabled": bool(config.auth_enabled), "grants": oauth_store.grants()}


@router.delete("/api/oauth/grants/{client_id:path}")
def revoke_grant(client_id: str, subject: str | None = None) -> dict[str, Any]:
    """Disconnect a client: every token it holds stops working at once.

    ``subject`` narrows it to one user's grant — the row the operator clicked
    — since a metadata-document client is one id shared by all its users.
    """
    revoked = oauth_store.revoke_client(client_id, subject=subject)
    if not revoked:
        raise HTTPException(status_code=404, detail=f"No live grant for {client_id}")
    return {"revoked": revoked, "client_id": client_id}


def public_path(path: str) -> bool:
    """Paths the auth middleware lets through: discovery and the OAuth
    endpoints, which authenticate (or sign the operator in) themselves."""
    return path.startswith("/.well-known/") or path.startswith("/oauth/")


def csrf_exempt(path: str) -> bool:
    """Endpoints a browser-based client calls cross-origin by design, and which
    no cookie authorizes, so a foreign ``Origin`` proves nothing."""
    return path in ("/oauth/token", "/oauth/register", "/oauth/revoke")


__all__ = ["router", "bearer_principal", "challenge", "public_path", "csrf_exempt"]
