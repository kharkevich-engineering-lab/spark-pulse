"""Who an MCP request is, for the auth middleware and the ``/mcp`` endpoint.

Two credentials matter here, and neither is the session cookie:

* ``mcp_api_token`` — a bearer token an MCP client running as a *program*
  presents, since a program cannot complete an OIDC redirect. With auth on,
  the middleware used to demand a cookie before the endpoint ever looked at
  the token, so a configured token let nothing in.
* the **internal token** — minted at random when this process starts, held
  only in memory, and carried by the requests an MCP tool makes against this
  app's own REST API. The tool call was already authenticated at ``/mcp``;
  this is how the inner request is recognised as that same caller rather
  than forwarding the outer credential, which the MCP authorization rules
  forbid (a server must not pass a token it received on to another API).
"""

from __future__ import annotations

import secrets
from typing import Any

from spark_pulse.config import config

#: Header the in-process tool calls carry.
INTERNAL_HEADER = "x-spark-pulse-internal"

#: Never leaves this process: not logged, not configured, not persisted.
_INTERNAL_TOKEN = secrets.token_urlsafe(32)

#: Who the middleware says made a request it let in on an MCP credential.
MCP_PRINCIPAL = {"sub": "mcp", "name": "MCP client"}


def internal_headers() -> dict[str, str]:
    """Headers for a request an MCP tool makes against this app."""
    return {INTERNAL_HEADER: _INTERNAL_TOKEN}


def is_internal(headers: Any) -> bool:
    presented = headers.get(INTERNAL_HEADER) if headers else None
    return bool(presented) and secrets.compare_digest(presented, _INTERNAL_TOKEN)


def bearer_matches(headers: Any) -> bool:
    """Whether the request presents the configured ``mcp_api_token``.

    False when no token is configured: an empty token is not a credential.
    """
    expected = config.mcp_api_token
    if not expected or not headers:
        return False
    scheme, _, presented = (headers.get("authorization") or "").partition(" ")
    return scheme.lower() == "bearer" and secrets.compare_digest(
        presented.strip(), expected
    )


def mcp_path() -> str:
    return "/" + config.mcp_path.strip("/")
