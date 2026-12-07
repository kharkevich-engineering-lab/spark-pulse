"""Who an MCP request is, for the auth middleware and the tools.

The caller at ``/mcp`` is authenticated by ``oauth.bearer_principal`` while
sign-in is on, and not at all while it is off. What lives here is the
**internal token**: minted at random when this process starts, held only in
memory, and carried by the requests an MCP tool makes against this app's own
REST API. The tool call was already authenticated at ``/mcp``; this is how
the inner request is recognised as that same caller rather than forwarding
the outer credential, which the MCP authorization rules forbid (a server must
not pass a token it received on to another API).

The inner request also carries *who* the caller is, so the REST API sees the
operator who approved the client rather than an anonymous "MCP". That header
is believed only beside a valid internal token, which nothing outside this
process holds.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from spark_pulse.config import config

#: Header the in-process tool calls carry.
INTERNAL_HEADER = "x-spark-pulse-internal"
#: The caller's identity, as JSON, believed only with the internal token.
PRINCIPAL_HEADER = "x-spark-pulse-principal"

#: Never leaves this process: not logged, not configured, not persisted.
_INTERNAL_TOKEN = secrets.token_urlsafe(32)

#: Who an inner request is when the caller was not identified (sign-in off).
MCP_PRINCIPAL = {"sub": "mcp", "name": "MCP client"}


def internal_headers(principal: dict[str, Any] | None = None) -> dict[str, str]:
    """Headers for a request an MCP tool makes against this app."""
    headers = {INTERNAL_HEADER: _INTERNAL_TOKEN}
    if principal:
        headers[PRINCIPAL_HEADER] = json.dumps(principal, default=str)
    return headers


def is_internal(headers: Any) -> bool:
    presented = headers.get(INTERNAL_HEADER) if headers else None
    return bool(presented) and secrets.compare_digest(presented, _INTERNAL_TOKEN)


def internal_principal(headers: Any) -> dict[str, Any]:
    """Who an internal request acts for: the header, or the anonymous MCP."""
    raw = headers.get(PRINCIPAL_HEADER) if headers else None
    if raw:
        try:
            principal = json.loads(raw)
        except ValueError:
            principal = None
        if isinstance(principal, dict) and principal:
            return principal
    return dict(MCP_PRINCIPAL)


def subject(principal: dict[str, Any] | None) -> str:
    """A stable key for a caller: what a task or a confirmation is bound to."""
    if not principal:
        return "anonymous"
    return str(principal.get("sub") or "anonymous")


def mcp_path() -> str:
    return "/" + config.mcp_path.strip("/")
