"""Ask the operator before a destructive tool runs.

2026-07-28 carries a server's question to the user inside the result: a
destructive ``tools/call`` from a client that declares form elicitation is
answered with ``resultType: "input_required"`` and one ``elicitation/create``
form asking whether to go ahead. The client asks the user and retries the same
call with ``inputResponses`` and the ``requestState`` it was given (Multi
Round-Trip Requests).

The ``requestState`` is what makes the retry trustworthy, since the spec
makes it attacker-controlled input. It is signed with a key that never leaves
the control plane (a per-process random one, or in HA mode the cluster key's
``confirmation`` subkey, so any replica can verify what another minted), and it
binds:

* **who** — the caller's subject, so one client's approval cannot be replayed
  by another;
* **what** — the tool and a digest of its exact arguments, so approving
  ``delete_model`` for one model does not delete another;
* **when** — five minutes, after which it is refused;
* **once** — a nonce consumed on use, because deleting is the kind of thing
  the spec says must be enforced single-use server-side. The spent nonces are
  rows (``mcp_confirm_used``), inserted under a primary key, so two replicas
  cannot both spend one confirmation (#316). Outside HA mode there is one
  process, so the spent nonces are a dict in memory and the table is never
  touched.

A client that declares no elicitation (and every 2025 client, whose
elicitation was a server-initiated request this server does not make) gets the
tool run as before: the server may not send a request the client cannot
answer, and refusing would take the tool away from it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Float, String, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db
from spark_pulse.mcp_tools import Tool

#: Signs every requestState outside HA mode. Restart and outstanding
#: confirmations lapse. (``mcp_auth._INTERNAL_TOKEN`` stays per process on
#: purpose: it authenticates only the in-process call, and deriving it would
#: turn a per-process secret into a permanent bearer credential for /api/*.)
_KEY = secrets.token_bytes(32)
STATE_SECONDS = 300
INPUT_KEY = "confirm"


class UsedNonce(db.Base):
    """A confirmation already spent: the digest of its nonce and its expiry."""

    __tablename__ = "mcp_confirm_used"

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[float] = mapped_column(Float, index=True, default=0.0)


def _signing_key(cluster_key: bytes | None) -> bytes:
    """The signing key: the cluster's subkey in HA mode, else this process's.

    ``cluster_key`` is what ``cluster.ha_key()`` answered, read once by the
    caller, which uses the same answer for everything else it does in HA mode.
    """
    if cluster_key is None:
        return _KEY
    return cluster.subkey("confirmation", key=cluster_key)


def _nonce_digest(nonce: Any) -> str:
    return hashlib.sha256(str(nonce).encode()).hexdigest()


@dataclass(frozen=True)
class Verified:
    """A state :func:`read_state` accepted, with the HA decision it made.

    Not a payload dict, so nothing can re-sign it: it exists only to be handed
    to :func:`consume`, which spends the nonce in the store this checked.
    """

    payload: dict[str, Any]
    ha: bool


class StateError(ValueError):
    """A requestState that is not ours, not this call's, or not usable."""


def wants_form(client_capabilities: Any) -> bool:
    """Whether the client declared form-mode elicitation on this request.

    An empty ``elicitation`` object means form, for backward compatibility.
    """
    if not isinstance(client_capabilities, dict):
        return False
    elicitation = client_capabilities.get("elicitation")
    if not isinstance(elicitation, dict):
        return False
    return not elicitation or isinstance(elicitation.get("form"), dict)


def applies(tool: Tool, client_capabilities: Any, *, modern: bool) -> bool:
    return modern and tool.destructive and wants_form(client_capabilities)


def _digest(tool: Tool, args: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"tool": tool.name, "arguments": args}, sort_keys=True, default=str
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_state(payload: dict[str, Any]) -> str:
    body = _b64(json.dumps(payload, sort_keys=True).encode())
    mac = _b64(
        hmac.new(_signing_key(cluster.ha_key()), body.encode(), hashlib.sha256).digest()
    )
    return f"{body}.{mac}"


def read_state(
    state: Any, *, tool: Tool, args: dict[str, Any], subject: str
) -> Verified:
    """The verified state for this call. Raises StateError.

    HA is decided here, once, and :func:`consume` spends the nonce in the same
    store (#416); the key file changing between the two cannot check it in one
    place and spend it in the other.
    """
    if not isinstance(state, str) or state.count(".") != 1:
        raise StateError("requestState is not one this server issued")
    body, mac = state.split(".")
    ha_key = cluster.ha_key()
    expected = _b64(
        hmac.new(_signing_key(ha_key), body.encode(), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(mac, expected):
        raise StateError("requestState is not one this server issued")
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, UnicodeDecodeError):
        raise StateError("requestState is not one this server issued") from None
    if payload.get("sub") != subject:
        raise StateError("requestState was issued to another caller")
    if payload.get("digest") != _digest(tool, args):
        raise StateError("requestState was issued for a different call")
    if float(payload.get("exp", 0)) < time.time():
        raise StateError("requestState expired; call the tool again")
    ha = ha_key is not None
    if _is_spent(_nonce_digest(payload.get("nonce")), ha=ha):
        raise StateError("requestState was already used; call the tool again")
    return Verified(payload, ha)


#: Expired rows are swept at most this often (a write path, so cheap enough).
SWEEP_SECONDS = 60.0
_last_sweep = 0.0


#: Spent nonces outside HA mode: digest -> expiry. One process, so no table.
_spent: dict[str, float] = {}
_spent_lock = threading.Lock()


def _is_ha() -> bool:
    return cluster.ha_key() is not None


def _is_spent(digest: str, *, ha: bool | None = None) -> bool:
    if not (_is_ha() if ha is None else ha):
        with _spent_lock:
            return digest in _spent
    with db.session_scope() as session:
        return session.get(UsedNonce, digest) is not None


def _sweep(
    now: float | None = None, *, force: bool = False, ha: bool | None = None
) -> None:
    global _last_sweep
    now = time.time() if now is None else now
    if not force and now - _last_sweep < SWEEP_SECONDS:
        return
    _last_sweep = now
    with _spent_lock:
        for digest in [d for d, exp in _spent.items() if exp < now]:
            del _spent[digest]
    if _is_ha() if ha is None else ha:
        with db.session_scope() as session:
            session.execute(delete(UsedNonce).where(UsedNonce.expires_at < now))


def consume(verified: Verified) -> None:
    """Spend the confirmation. The primary key makes it once across replicas:
    the insert that loses the race raises, and nothing runs. The store is the
    one :func:`read_state` checked (``verified.ha``)."""
    payload, ha = verified.payload, verified.ha
    _sweep(ha=ha)
    digest = _nonce_digest(payload["nonce"])
    # Kept past the state's own expiry by one more window, so clock skew
    # between replicas cannot make a spent nonce look new.
    expires = float(payload["exp"]) + STATE_SECONDS
    if not ha:
        with _spent_lock:
            if digest in _spent:
                raise StateError("requestState was already used; call the tool again")
            _spent[digest] = expires
        return
    try:
        with db.session_scope() as session:
            session.add(UsedNonce(digest=digest, expires_at=expires))
    except IntegrityError:
        raise StateError("requestState was already used; call the tool again") from None


def describe(tool: Tool, args: dict[str, Any]) -> str:
    shown = ", ".join(
        f"{key}={json.dumps(value, default=str)}" for key, value in sorted(args.items())
    )
    return f"{tool.title}" + (f" ({shown})" if shown else "") + "?"


def ask(tool: Tool, args: dict[str, Any], *, subject: str) -> dict[str, Any]:
    """The ``input_required`` result for a destructive call."""
    state = sign_state(
        {
            "sub": subject,
            "tool": tool.name,
            "digest": _digest(tool, args),
            "exp": time.time() + STATE_SECONDS,
            "nonce": secrets.token_hex(16),
        }
    )
    return {
        "resultType": "input_required",
        "inputRequests": {
            INPUT_KEY: {
                "method": "elicitation/create",
                "params": {
                    "mode": "form",
                    "message": (
                        f"Spark Pulse: {describe(tool, args)} "
                        f"{tool.description.split('. ')[0].rstrip('.')}."
                    ),
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "confirm": {
                                "type": "boolean",
                                "title": "Go ahead",
                                "description": "This cannot be undone.",
                                "default": False,
                            }
                        },
                        "required": ["confirm"],
                    },
                },
            }
        },
        "requestState": state,
    }


def answer(params: dict[str, Any]) -> str | None:
    """The user's answer to the confirmation in ``params``:
    ``"yes"``, ``"no"`` (with why), or None when it was not answered."""
    responses = params.get("inputResponses")
    if not isinstance(responses, dict) or INPUT_KEY not in responses:
        return None
    reply = responses[INPUT_KEY]
    if not isinstance(reply, dict):
        return None
    action = reply.get("action")
    content = reply.get("content") if isinstance(reply.get("content"), dict) else {}
    if action == "accept" and content.get("confirm") is True:
        return "yes"
    if action == "accept":
        return "no: not confirmed"
    if action == "decline":
        return "no: declined"
    return "no: dismissed"


__all__ = ["StateError", "answer", "applies", "ask", "consume", "read_state"]
