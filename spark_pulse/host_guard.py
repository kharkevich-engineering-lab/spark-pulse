"""Which ``Host`` names this server answers to while sign-in is off.

With sign-in off the API trusts whoever can reach it, and a browser is the one
caller an operator does not control: a page on another site can point its own
name at this machine's address and then talk to the API as a same-origin site.
The ``Origin`` check cannot see that, because the request is same-origin by the
page's own name. What does differ is the ``Host`` it sends, so a request whose
``Host`` is not a name this machine is known by is refused.

In simulation (dev server, tests) nothing is refused. Accepted: an IP literal, ``localhost``, a single-label name or one under a private-use suffix (``.local``, ``.lan``, ``.home.arpa``, ``.internal``, ``.localhost``), this machine's hostname (bare, ``.local``
and under its own domain), the host of ``external_url`` and of the control
plane's advertise URL, and anything in ``allowed_hosts``
(``SPARK_PULSE_ALLOWED_HOSTS``, comma separated). With sign-in on the check is
off: a session cookie is only ever sent to the name it was issued for.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import logging
import socket
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from spark_pulse.config import config

logger = logging.getLogger(__name__)

#: Suffixes reserved for private networks (RFC 6761, RFC 8375, mDNS): a public
#: site cannot be served under them, so a name there is the operator's own.
_PRIVATE_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal", ".localhost")

#: Refused hosts already logged, so a probe loop writes one line, not thousands.
_logged: set[str] = set()

#: Paths that authenticate themselves (a token, mTLS, a hash the node
#: checks) or that a probe asks without knowing a name.
_EXEMPT = frozenset({"/health", "/agent/bin", "/agent/bundle"})

#: The name the MCP bridge gives its in-process requests to this app.
_INTERNAL_HOST = "spark-pulse.internal"


def split_host(value: str) -> str:
    """The host part of a ``Host`` header, lower-case, without port or brackets."""
    text = (value or "").strip().lower()
    if text.startswith("["):
        return text[1:].split("]", 1)[0]
    if text.count(":") == 1:
        text = text.split(":", 1)[0]
    return text.rstrip(".")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    return True


@functools.lru_cache(maxsize=1)
def machine_names() -> frozenset[str]:
    """This machine's own names: hostname, ``.local`` and its domain."""
    names: set[str] = {"localhost"}
    try:
        host = socket.gethostname().lower()
    except OSError:  # pragma: no cover
        return frozenset(names)
    short = host.split(".", 1)[0]
    if host:
        names.update({host, short, f"{short}.local"})
    try:
        fqdn = socket.getfqdn().lower()
    except OSError:  # pragma: no cover
        fqdn = ""
    if fqdn and "." in fqdn and fqdn.split(".", 1)[0] == short:
        names.add(fqdn)
    return frozenset(names)


def _url_host(url: str) -> str:
    try:
        return split_host(urlsplit(url).netloc) if url else ""
    except ValueError:
        return ""


def _env_hosts() -> list[str]:
    raw = os.environ.get("SPARK_PULSE_ALLOWED_HOSTS", "")
    return [h.strip().lower() for h in raw.split(",") if h.strip()]


def host_is_allowed(header: str | None) -> bool:
    if os.environ.get("SIMULATION_MODE", "0") == "1":
        return True  # the dev server and the test clients name themselves freely
    host = split_host(header or "")
    if not host:
        return True  # HTTP/1.0 or a bare client: nothing for a browser to rebind
    if _is_ip(host) or host in machine_names():
        return True
    if host == _INTERNAL_HOST:
        return True
    # A single label ("spark") cannot be a public site's name, and neither can
    # one under a private-use suffix.
    if "." not in host or host.endswith(_PRIVATE_SUFFIXES):
        return True
    extra = {
        _url_host(config.external_url),
        _url_host(config.advertise_url),
        *config.allowed_hosts,
        *_env_hosts(),
    }
    return host in extra


def refusal_detail(header: str) -> str:
    name = split_host(header)
    return (
        f"Host {header!r} is not one this server answers to while sign-in is off. "
        f'To allow it, add "{name}" to allowed_hosts in ~/.config/spark-pulse/'
        f'settings.json (for example "allowed_hosts": ["{name}"]) and restart, or '
        f"set SPARK_PULSE_ALLOWED_HOSTS={name}. Or use the machine's IP address, "
        "or set external_url. Turning sign-in on removes this check."
    )


class HostGuard:
    """Refuse a request whose ``Host`` is not a name this machine answers to."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or config.auth_enabled:
            await self.app(scope, receive, send)
            return
        if scope.get("path") in _EXEMPT:
            await self.app(scope, receive, send)
            return
        header = ""
        for key, value in scope.get("headers", []):
            if key == b"host":
                header = value.decode("latin-1")
                break
        if host_is_allowed(header):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        name = split_host(header)
        if name not in _logged and len(_logged) < 256:
            _logged.add(name)
            logger.warning(
                'Refused Host %r while sign-in is off; to allow it add "%s" to '
                "allowed_hosts in settings.json",
                header,
                name,
            )
        response = JSONResponse({"detail": refusal_detail(header)}, status_code=421)
        await response(scope, receive, send)
