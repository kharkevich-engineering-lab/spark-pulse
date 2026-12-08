"""The control plane's half of one node serving a snapshot to one peer (#294).

An agent serves a snapshot only against a **ticket** this module mints. mTLS
says *who* may connect (a node certificate chaining to the cluster CA, whose
SPIFFE id must be the ticket's destination); the ticket says *which snapshot
and which files*, so a compromised peer cannot read another node's whole cache.

* A fresh random key per serve is handed to the source agent as its
  ``ticket_verifier`` — no agent holds a long-lived secret.
* The ticket is ``HMAC-SHA256(key, dest ‖ src ‖ repo_path ‖ revision ‖
  sha256(file list) ‖ expires ‖ nonce)`` (newline-separated), carried with its
  claims as ``v1.<base64url JSON>.<hex MAC>``. It names both nodes, lasts at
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
import secrets
import time
from typing import Any, Sequence


#: The longest a serve (and so a ticket) lives.
MAX_TTL_SECONDS = 900

#: The default: ten minutes is ample for a handshake and the first requests.
DEFAULT_TTL_SECONDS = 600

VERSION = "v1"


def new_key() -> bytes:
    """A fresh per-serve key: 32 random bytes."""
    return secrets.token_bytes(32)


def files_hash(files: Sequence[str]) -> str:
    """Hex SHA-256 of the sorted file list, newline-joined."""
    return hashlib.sha256("\n".join(sorted(files)).encode()).hexdigest()


def _canonical(claims: dict[str, Any]) -> str:
    return "\n".join(
        [
            claims["dest"],
            claims["src"],
            claims["repo_path"],
            claims["revision"],
            claims["files_sha256"],
            str(claims["expires"]),
            claims["nonce"],
        ]
    )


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
    tag = hmac.new(key, _canonical(claims).encode(), hashlib.sha256).hexdigest()
    body = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":")).encode()
    ).rstrip(b"=")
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
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except ValueError as exc:
        raise ValueError(f"malformed ticket: {exc}") from exc
    expected = hmac.new(key, _canonical(claims).encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[2]):
        raise ValueError("ticket signature does not match")
    if claims["files_sha256"] != files_hash(claims["files"]):
        raise ValueError("ticket file list does not match its hash")
    return claims


# ── Which addresses the source binds, and the serve itself ───────────────────


def serve_addresses(source: Any, *, route: Any | None = None) -> list[str]:
    """The addresses a source node binds its listener on, fabric first.

    A node's fabric addresses are the cable between it and its peers, and bulk
    bytes take the fabric (``node_service.transfer_route``); the registered
    address, usually Wi-Fi or the management LAN, comes last so a peer that
    shares no fabric subnet with it (a mesh node's other peers, or a dedicated
    control node) still has something to dial. Never ``0.0.0.0``: the agent
    refuses it.
    """
    registered = (getattr(source, "address", "") or "").strip()
    fabric = [a for a in getattr(source, "fabric_addresses", ()) if a]
    ordered: list[str] = []
    if route is not None and getattr(route, "address", ""):
        ordered.append(str(route.address))
    ordered.extend(fabric)
    if registered:
        ordered.append(registered)
    out: list[str] = []
    for address in ordered:
        if address and address not in out:
            out.append(address)
    return out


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
    route: Any | None = None,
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
    served = service.serve_snapshot(
        repo_path, revision, serve_addresses(source, route=route), key, ttl_seconds
    )
    return {
        "serve_id": served.serve_id,
        "port": int(served.port),
        "addresses": list(served.addresses),
        "expires_unix": int(served.expires_unix),
        "ticket": ticket,
        "source": source.id,
        "dest": dest.id,
    }


def stop_serve(source: Any, serve_id: str, *, services: Any | None = None) -> bool:
    """Close a serve on ``source``. ``False`` when it was already gone."""
    from spark_pulse import tools
    from spark_pulse.tools.download_target import node_ref

    resolve = services or tools.node_service.NodeServices()
    return bool(resolve(node_ref(source)).stop_serve(serve_id))
