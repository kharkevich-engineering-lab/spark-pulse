"""The control plane's half of one node serving a snapshot to one peer (#294).

An agent serves a snapshot only against a **ticket** this module mints. mTLS
says *who* may connect (a node certificate chaining to the cluster CA, whose
SPIFFE id must be the ticket's destination); the ticket says *which snapshot
and which files*, so a compromised peer cannot read another node's whole cache.

* A fresh random key per serve is handed to the source agent as its
  ``ticket_verifier`` — no agent holds a long-lived secret.
* The ticket is ``v1.<base64url JSON claims>.<hex HMAC-SHA256(key, those JSON
  bytes)>``: the MAC covers the bytes as carried, so the agent verifies before
  it parses. It names both nodes, lasts at
  most fifteen minutes, and is spent once its file set has been read.
* The agent (``agent/src/executor/serve.rs``) is the verifier and agrees with
  this module byte for byte; ``tests/test_snapshot_ticket.py`` and the agent's
  own tests hold the same golden ticket.

What this module does *not* do is pull and write the snapshot, or choose which
of the source's addresses the destination dials: those are replication (#313).
It does decide which addresses the source *binds*: its fabric addresses first
(bulk bytes take the fabric, as ``node_service.transfer_route`` already says for
SSH), its registered address last.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from typing import Any, Sequence

#: The longest a serve (and so a ticket) lives.
MAX_TTL_SECONDS = 900

#: The default: ten minutes is ample for a handshake and the first requests.
DEFAULT_TTL_SECONDS = 600

VERSION = "v1"

logger = logging.getLogger(__name__)


def new_key() -> bytes:
    """A fresh per-serve key: 32 random bytes."""
    return secrets.token_bytes(32)


def files_hash(files: Sequence[str]) -> str:
    """Hex SHA-256 of the sorted file list, newline-joined."""
    return hashlib.sha256("\n".join(sorted(files)).encode()).hexdigest()


def mint(
    key: bytes,
    *,
    dest: str,
    src: str,
    repo_path: str,
    revision: str,
    files: Sequence[str],
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    nonce: str | None = None,
    now: float | None = None,
) -> str:
    """A ticket for ``dest`` to read exactly ``files`` from ``src``.

    ``dest`` and ``src`` are the nodes' *agent* ids (the ids in their
    certificates' SPIFFE URIs). ``repo_path`` is the string the serve is started
    with, so the two cannot drift. Raises ``ValueError`` for a ttl outside
    ``1..900`` or a path no agent would serve.
    """
    if not 1 <= int(ttl_seconds) <= MAX_TTL_SECONDS:
        raise ValueError(f"a ticket lives 1 to {MAX_TTL_SECONDS} seconds")
    paths = [str(f) for f in files]
    if not paths:
        raise ValueError("a ticket needs at least one file")
    for path in paths:
        parts = path.split("/")
        if (
            not path
            or "\n" in path
            or "\0" in path
            or any(p in ("", ".", "..") for p in parts)
        ):
            raise ValueError(f"{path!r} is not a path inside a snapshot")
    claims: dict[str, Any] = {
        "dest": dest,
        "src": src,
        "repo_path": repo_path,
        "revision": revision,
        "files": paths,
        "files_sha256": files_hash(paths),
        "expires": int((now if now is not None else time.time()) + int(ttl_seconds)),
        "nonce": nonce or secrets.token_hex(16),
    }
    # The MAC covers the claims' JSON bytes exactly as carried, so the agent
    # authenticates a ticket before it parses one.
    raw = json.dumps(claims, separators=(",", ":")).encode()
    tag = hmac.new(key, raw, hashlib.sha256).hexdigest()
    body = base64.urlsafe_b64encode(raw).rstrip(b"=")
    return f"{VERSION}.{body.decode()}.{tag}"


def open_ticket(key: bytes, ticket: str) -> dict[str, Any]:
    """Check a ticket's shape, signature and file list; return its claims.

    The agent's verifier, in Python, so a test can hold the two together and the
    control plane can read back what it minted. Expiry, source, snapshot and
    replay are the listener's to judge, as they are in the agent.
    """
    parts = ticket.strip().split(".", 2)
    if len(parts) != 3 or parts[0] != VERSION:
        raise ValueError("malformed ticket: expected v1.<claims>.<mac>")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except ValueError as exc:
        raise ValueError(f"malformed ticket: {exc}") from exc
    expected = hmac.new(key, raw, hashlib.sha256).hexdigest()
    # Bytes, not str: compare_digest raises TypeError on a non-ASCII string.
    if not hmac.compare_digest(expected.encode(), parts[2].encode()):
        raise ValueError("ticket signature does not match")
    try:
        claims = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"malformed ticket: {exc}") from exc
    if not isinstance(claims, dict):
        raise ValueError("malformed ticket: the claims are not an object")
    files = claims.get("files")
    if files is None:
        raise ValueError("malformed ticket: files is missing")
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        raise ValueError("malformed ticket: files is not a list of paths")
    if not files:
        # `sign` never writes one, so an empty list is not ours.
        raise ValueError("malformed ticket: files is empty")
    try:
        matches = claims["files_sha256"] == files_hash(files)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"malformed ticket: missing or invalid {exc!s}") from exc
    if not matches:
        raise ValueError("ticket file list does not match its hash")
    return claims


# ── Which addresses the source binds, and the serve itself ───────────────────


def _same_24(a: str, b: str) -> bool:
    import ipaddress

    try:
        left = ipaddress.ip_network(f"{a}/24", strict=False)
        return ipaddress.ip_address(b) in left
    except ValueError:
        return False


def serve_addresses(source: Any, dest: Any) -> dict[str, Any]:
    """The one address a source binds, and why.

    The cable between two machines is a ``/24`` their fabric addresses share,
    and bulk bytes take it (``llama_cpp.rpc_endpoint``'s rule). When the source
    and the destination share one, **only** that fabric address is bound: the
    listener is never also open on the management network. With no shared
    fabric the registered address is the explicit fallback, and the answer says
    so (``via_fabric: False`` and a ``reason``) so it is logged and surfaced on
    the plan rather than inferred from a slow transfer. Never ``0.0.0.0``: the
    agent refuses it.
    """
    registered = (getattr(source, "address", "") or "").strip()
    theirs = [a for a in getattr(dest, "fabric_addresses", ()) if a]
    for mine in (a for a in getattr(source, "fabric_addresses", ()) if a):
        if any(_same_24(mine, other) for other in theirs):
            return {
                "addresses": [mine],
                "via_fabric": True,
                "reason": f"{mine} shares a fabric subnet with the destination",
            }
    if not registered:
        raise ValueError("the source node has no address to serve on")
    return {
        "addresses": [registered],
        "via_fabric": False,
        "reason": (
            "no fabric subnet is shared with the destination, so the registered "
            f"address {registered} is used"
        ),
    }


def agent_id_of(record: Any) -> str:
    """The id a node's *agent* carries in its certificate.

    The control node's agent is enrolled under an id of its own
    (``runtime.control_node_id``), not the registry's.
    """
    from spark_pulse.agent import runtime as agent_runtime

    if getattr(record, "is_control_plane", False):
        current = agent_runtime.current()
        if current is not None and current.control_node_id:
            return str(current.control_node_id)
    return str(record.id)


def serve_to_peer(
    *,
    source: Any,
    dest: Any,
    repo_path: str,
    revision: str,
    files: Sequence[str],
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    services: Any | None = None,
) -> dict[str, Any]:
    """Open a listener on ``source`` for ``dest`` and return what to dial.

    Mints the per-serve key, asks the source agent to serve, and mints the
    ticket for the destination. The answer carries the ``serve_id`` to stop it
    with, the ``port``, the addresses actually bound (the destination tries them
    in order), the ticket and the expiry. Raises whatever the transport raises
    for a node that cannot be asked; the node refuses the rest by name.
    """
    from spark_pulse import tools

    key = new_key()
    ticket = mint(
        key,
        dest=agent_id_of(dest),
        src=agent_id_of(source),
        repo_path=repo_path,
        revision=revision,
        files=files,
        ttl_seconds=ttl_seconds,
    )
    resolve = services or tools.node_service.NodeServices()
    from spark_pulse.tools.download_target import node_ref

    service = resolve(node_ref(source))
    chosen = serve_addresses(source, dest)
    if not chosen["via_fabric"]:
        logger.warning("snapshot serve on %s: %s", source.id, chosen["reason"])
    served = service.serve_snapshot(
        repo_path, revision, chosen["addresses"], key, ttl_seconds
    )
    return {
        "serve_id": served.serve_id,
        "port": int(served.port),
        "addresses": list(served.addresses),
        "expires_unix": int(served.expires_unix),
        "ticket": ticket,
        "via_fabric": chosen["via_fabric"],
        "address_reason": chosen["reason"],
        "source": source.id,
        "dest": dest.id,
    }


def stop_serve(source: Any, serve_id: str, *, services: Any | None = None) -> bool:
    """Close a serve on ``source``. ``False`` when it was already gone."""
    from spark_pulse import tools
    from spark_pulse.tools.download_target import node_ref

    resolve = services or tools.node_service.NodeServices()
    return bool(resolve(node_ref(source)).stop_serve(serve_id))
