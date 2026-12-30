"""The OAuth 2.1 authorization server's state: clients, codes and tokens.

Spark Pulse is the authorization server for its own MCP endpoint (see
``spark_pulse.oauth``), so it keeps what one has to: the clients that have
registered or presented a metadata document, the authorization codes waiting
to be redeemed, and the access and refresh tokens it has issued.

**No token or code is stored in clear.** Each is a random bearer value handed
to the client once; the row keeps its SHA-256, which is enough to recognise it
and useless to anybody who reads the database. A client secret is held the
same way.

A refresh token belongs to a *family*: the one issued with the first access
token and every one rotated from it. Presenting a refresh token that has
already been rotated is a replay — somebody else holds a copy — and revokes
the whole family, which is OAuth 2.1's answer to a stolen refresh token.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    String,
    Text,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope

ACCESS_TOKEN_SECONDS = 3600
REFRESH_TOKEN_SECONDS = 30 * 24 * 3600
CODE_SECONDS = 600
#: A refresh family ends this long after its first token, however often it is
#: rotated. The client signs in again.
FAMILY_SECONDS = 90 * 24 * 3600


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_secret() -> str:
    return secrets.token_urlsafe(32)


class OAuthClient(Base):
    """A client: dynamically registered, or known by its metadata document."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    #: ``registered`` (RFC 7591) or ``metadata`` (a Client ID Metadata
    #: Document, whose URL is the client id).
    kind: Mapped[str] = mapped_column(String(16), default="registered")
    client_name: Mapped[str] = mapped_column(Text, default="")
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, default=list)
    token_endpoint_auth_method: Mapped[str] = mapped_column(String(32), default="none")
    client_secret_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, default=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "kind": self.kind,
            "client_name": self.client_name,
            "redirect_uris": list(self.redirect_uris or []),
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "created_at": self.created_at,
        }


class OAuthCode(Base):
    """An authorization code, between the redirect and the token request."""

    __tablename__ = "oauth_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(512))
    redirect_uri: Mapped[str] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(String(128))
    scope: Mapped[str] = mapped_column(Text, default="")
    resource: Mapped[str] = mapped_column(Text, default="")
    user: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[float] = mapped_column(Float, index=True)


class OAuthToken(Base):
    """An access or refresh token this server issued."""

    __tablename__ = "oauth_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # access · refresh
    client_id: Mapped[str] = mapped_column(String(512), index=True)
    family: Mapped[str] = mapped_column(String(64), index=True)
    scope: Mapped[str] = mapped_column(Text, default="")
    resource: Mapped[str] = mapped_column(Text, default="")
    user: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[float] = mapped_column(Float, index=True)
    created_at: Mapped[float] = mapped_column(Float, default=0.0)
    #: A rotated refresh token stays, marked, so its replay is recognised.
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class OAuthPending(Base):
    """A consent request between the page that shows it and the answer (#286).

    Keyed by the SHA-256 of the ``request_id`` the page carries; the session
    that saw the page is held the same way, so the table holds nothing a
    reader could replay. It lives in the database, not in the process, so a
    request proxied through a standby, or a leader that changed between the
    two halves, loses nothing.
    """

    __tablename__ = "oauth_pending"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[float] = mapped_column(Float, index=True)


class AuthPending(Base):
    """An OIDC login in flight: the ``state``, its nonce and where to return."""

    __tablename__ = "auth_pending"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(128))
    return_to: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[float] = mapped_column(Float, index=True)


# ── Clients ──────────────────────────────────────────────────────────────────


def save_client(
    *,
    client_id: str,
    kind: str,
    client_name: str,
    redirect_uris: list[str],
    token_endpoint_auth_method: str = "none",
    client_secret: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    with session_scope() as db:
        row = db.get(OAuthClient, client_id)
        if row is None:
            row = OAuthClient(client_id=client_id, created_at=time.time())
            db.add(row)
        row.kind = kind
        row.client_name = client_name
        row.redirect_uris = list(redirect_uris)
        row.token_endpoint_auth_method = token_endpoint_auth_method
        if client_secret is not None:
            row.client_secret_hash = digest(client_secret)
        row.metadata_ = metadata or {}
        db.flush()
        return row.to_dict()


def get_client(client_id: str) -> dict[str, Any] | None:
    with session_scope() as db:
        row = db.get(OAuthClient, client_id)
        return None if row is None else row.to_dict()


def client_secret_matches(client_id: str, secret: str) -> bool:
    with session_scope() as db:
        row = db.get(OAuthClient, client_id)
        if row is None or not row.client_secret_hash:
            return False
        return secrets.compare_digest(row.client_secret_hash, digest(secret))


# ── Codes ────────────────────────────────────────────────────────────────────


def issue_code(
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    scope: str,
    resource: str,
    user: dict[str, Any],
) -> str:
    code = new_secret()
    with session_scope() as db:
        db.execute(delete(OAuthCode).where(OAuthCode.expires_at <= time.time()))
        db.add(
            OAuthCode(
                code_hash=digest(code),
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                scope=scope,
                resource=resource,
                user=user,
                expires_at=time.time() + CODE_SECONDS,
            )
        )
    return code


def redeem_code(code: str) -> dict[str, Any] | None:
    """The code's grant, once: a code is deleted as it is read.

    One atomic delete-and-return (:func:`_take`): of two replicas redeeming the
    same code at once exactly one gets the grant, which a read followed by a
    delete does not promise on PostgreSQL. A code that is expired (or was taken
    by the other caller) is not returned, but its row is still deleted, so an
    expired code presented once is cleared as it always was.
    """
    now = time.time()
    with session_scope() as db:
        row = _take(
            db,
            OAuthCode,
            OAuthCode.code_hash,
            digest(code),
            (
                OAuthCode.client_id,
                OAuthCode.redirect_uri,
                OAuthCode.code_challenge,
                OAuthCode.scope,
                OAuthCode.resource,
                OAuthCode.user,
                OAuthCode.expires_at,
            ),
            now,
        )
    if row is None:
        with session_scope() as db:
            db.execute(
                delete(OAuthCode).where(
                    OAuthCode.code_hash == digest(code),
                    OAuthCode.expires_at <= now,
                )
            )
        return None
    return {
        "client_id": row[0],
        "redirect_uri": row[1],
        "code_challenge": row[2],
        "scope": row[3],
        "resource": row[4],
        "user": row[5] or {},
        "expires_at": row[6],
    }


# ── Tokens ───────────────────────────────────────────────────────────────────


def issue_tokens(
    *,
    client_id: str,
    scope: str,
    resource: str,
    user: dict[str, Any],
    family: str | None = None,
) -> dict[str, Any]:
    """A fresh access token and refresh token, in ``family`` or a new one."""
    access, refresh = new_secret(), new_secret()
    now = time.time()
    # A new family is named for the moment it began, which is how its absolute
    # lifetime is known without a column of its own.
    family = family or f"{int(now)}.{secrets.token_hex(16)}"
    ends = _family_start(family) + FAMILY_SECONDS
    with session_scope() as db:
        db.execute(delete(OAuthToken).where(OAuthToken.expires_at <= now))
        for value, kind, ttl in (
            (access, "access", ACCESS_TOKEN_SECONDS),
            (refresh, "refresh", REFRESH_TOKEN_SECONDS),
        ):
            db.add(
                OAuthToken(
                    token_hash=digest(value),
                    kind=kind,
                    client_id=client_id,
                    family=family,
                    scope=scope,
                    resource=resource,
                    user=user,
                    expires_at=min(now + ttl, ends),
                    created_at=now,
                )
            )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": ACCESS_TOKEN_SECONDS,
        "scope": scope,
    }


def _family_stamped(family: str) -> bool:
    return family.partition(".")[0].isdigit() and "." in family


def _family_start(family: str) -> float:
    """When ``family`` began: the time its name carries (now, if it has none)."""
    if _family_stamped(family):
        return float(family.partition(".")[0])
    return time.time()


def _live(row: OAuthToken | None, kind: str) -> bool:
    return (
        row is not None
        and row.kind == kind
        and not row.revoked
        and row.expires_at > time.time()
    )


def access_token(value: str) -> dict[str, Any] | None:
    """The grant behind a live access token, or None."""
    with session_scope() as db:
        row = db.get(OAuthToken, digest(value))
        if not _live(row, "access"):
            return None
        return {
            "client_id": row.client_id,
            "scope": row.scope,
            "resource": row.resource,
            "user": row.user or {},
        }


def rotate_refresh(value: str, client_id: str) -> dict[str, Any] | str:
    """Exchange a refresh token for a new pair, or say why not.

    Returns the new tokens (with the grant's ``resource``) or an error string.
    A refresh token presented twice revokes its whole family.
    """
    with session_scope() as db:
        row = db.get(OAuthToken, digest(value))
        if row is None or row.kind != "refresh":
            return "unknown refresh token"
        if row.client_id != client_id:
            return "refresh token was issued to another client"
        if row.revoked:
            db.execute(
                update(OAuthToken)
                .where(OAuthToken.family == row.family)
                .values(revoked=True)
            )
            return "refresh token was already used; its grant is revoked"
        if row.expires_at <= time.time():
            return "refresh token expired"
        if not _family_stamped(row.family):
            # A family from before names carried their start: stamp it, once,
            # with its oldest remaining token, so it ends 90 days after that
            # and not 90 days after each rotation.
            oldest = db.execute(
                select(func.min(OAuthToken.created_at)).where(
                    OAuthToken.family == row.family
                )
            ).scalar()
            legacy_name = row.family
            stamped = f"{int(oldest or time.time())}.{legacy_name}"
            # Conditional on the name still being the old one: of two
            # concurrent rotations the second matches nothing, and both then
            # use the name the first stored.
            db.execute(
                update(OAuthToken)
                .where(OAuthToken.family == legacy_name)
                .values(family=stamped)
            )
            row.family = db.execute(
                select(OAuthToken.family).where(OAuthToken.token_hash == row.token_hash)
            ).scalar_one()
        if time.time() - _family_start(row.family) >= FAMILY_SECONDS:
            db.execute(
                update(OAuthToken)
                .where(OAuthToken.family == row.family)
                .values(revoked=True)
            )
            return "the grant reached its lifetime; connect the client again"
        row.revoked = True
        grant = {
            "client_id": row.client_id,
            "scope": row.scope,
            "resource": row.resource,
            "user": row.user or {},
            "family": row.family,
        }
        # The access tokens of the old pair go with it.
        db.execute(
            update(OAuthToken)
            .where(OAuthToken.family == row.family, OAuthToken.kind == "access")
            .values(revoked=True)
        )
    tokens = issue_tokens(
        client_id=grant["client_id"],
        scope=grant["scope"],
        resource=grant["resource"],
        user=grant["user"],
        family=grant["family"],
    )
    return {**tokens, "resource": grant["resource"]}


def revoke_token(value: str) -> None:
    """Revoke a token and, for a refresh token, its whole grant (RFC 7009)."""
    with session_scope() as db:
        row = db.get(OAuthToken, digest(value))
        if row is None:
            return
        if row.kind == "refresh":
            db.execute(
                update(OAuthToken)
                .where(OAuthToken.family == row.family)
                .values(revoked=True)
            )
        else:
            row.revoked = True


def grants() -> list[dict[str, Any]]:
    """Every live grant: one per client and user.

    ``renewed_at`` is when its newest refresh token was issued: at the sign-in,
    then each time the client traded one for new tokens.
    """
    now = time.time()
    with session_scope() as db:
        rows = db.execute(
            select(OAuthToken).where(
                OAuthToken.kind == "refresh",
                OAuthToken.revoked.is_(False),
                OAuthToken.expires_at > now,
            )
        ).scalars()
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            user = row.user or {}
            subject = str(user.get("sub", ""))
            key = (row.client_id, subject)
            entry = found.get(key)
            if entry is None or row.created_at > entry["renewed_at"]:
                client = db.get(OAuthClient, row.client_id)
                found[key] = {
                    "client_id": row.client_id,
                    "subject": subject,
                    "client_name": client.client_name if client else "",
                    "user": user.get("email") or user.get("name") or subject,
                    "renewed_at": row.created_at,
                    "scope": row.scope,
                }
    return sorted(found.values(), key=lambda g: -g["renewed_at"])


def revoke_client(client_id: str, *, subject: str | None = None) -> int:
    """Revoke the tokens issued to ``client_id`` — only ``subject``'s when one
    is named; how many were live."""
    with session_scope() as db:
        rows = db.execute(
            select(OAuthToken).where(
                OAuthToken.client_id == client_id, OAuthToken.revoked.is_(False)
            )
        ).scalars()
        revoked = 0
        for row in rows:
            if subject is not None and str((row.user or {}).get("sub", "")) != subject:
                continue
            row.revoked = True
            revoked += 1
        return revoked


def forget_unused_clients(created_before: float) -> int:
    """Delete registered clients made before ``created_before`` that hold no
    live token; how many. Metadata-document clients are kept — their id is a
    URL anyone can present again, and they take no slot."""
    now = time.time()
    with session_scope() as db:
        live = set(
            db.execute(
                select(OAuthToken.client_id).where(
                    OAuthToken.revoked.is_(False), OAuthToken.expires_at > now
                )
            ).scalars()
        )
        stale = [
            row
            for row in db.execute(
                select(OAuthClient).where(
                    OAuthClient.kind == "registered",
                    OAuthClient.created_at < created_before,
                )
            ).scalars()
            if row.client_id not in live
        ]
        for row in stale:
            db.execute(delete(OAuthCode).where(OAuthCode.client_id == row.client_id))
            db.delete(row)
        return len(stale)


# ── Pending authorisations and logins (#286) ─────────────────────────────────


#: Most live pending rows a table holds. A flood of logins must not push a
#: legitimate one out, so a full table of live rows refuses the *new* one
#: (:class:`PendingFull`) and only expired rows are ever dropped.
MAX_PENDING = 1000
#: Between two sweeps of expired rows. A take never waits on one: it refuses an
#: expired row itself.
SWEEP_SECONDS = 30.0
_last_sweep: dict[str, float] = {}


class PendingFull(Exception):
    """Every slot of a pending table holds a live row."""


def _supports_returning(db) -> bool:
    """Whether ``DELETE ... RETURNING`` runs here: PostgreSQL always, SQLite
    from 3.35."""
    if db.get_bind().dialect.name != "sqlite":
        return True
    import sqlite3

    return sqlite3.sqlite_version_info >= (3, 35, 0)


def _room(db, model, *, now: float) -> bool:
    """Whether a pending table can take one more row.

    Expired rows are swept (throttled), and past the cap they are swept at
    once; a live row is never dropped. False when the table is full of them.
    """
    name = model.__tablename__
    if now - _last_sweep.get(name, 0.0) >= SWEEP_SECONDS:
        _last_sweep[name] = now
        db.execute(delete(model).where(model.expires_at <= now))
    count = db.execute(select(func.count()).select_from(model)).scalar() or 0
    if count >= MAX_PENDING:
        db.execute(delete(model).where(model.expires_at <= now))
        count = db.execute(select(func.count()).select_from(model)).scalar() or 0
    return count < MAX_PENDING


def _take(db, model, key_column, key_value, columns: tuple, now: float):
    """Delete one unexpired row (``expires_at > now``) by key and return
    ``columns``, or None.

    Atomic: one ``DELETE ... RETURNING`` where the database has it, else a
    ``SELECT`` and a ``DELETE`` whose row count must be one, in the same
    transaction. Either way, of two callers exactly one gets the row.
    """
    # Expired at ``expires_at`` itself, as a token is: the fallback in
    # :func:`redeem_code` clears ``<= now``, so every row is one or the other.
    where = (key_column == key_value, model.expires_at > now)
    if _supports_returning(db):
        row = db.execute(delete(model).where(*where).returning(*columns)).first()
        return None if row is None else tuple(row)
    row = db.execute(select(*columns).where(*where)).first()
    if row is None:
        return None
    gone = db.execute(delete(model).where(*where))
    return tuple(row) if gone.rowcount == 1 else None


def put_pending(
    key: str, session_token: str, payload: dict[str, Any], ttl: float
) -> None:
    """Remember a consent request until it is answered or ``ttl`` passes."""
    now = time.time()
    with session_scope() as db:
        room = _room(db, OAuthPending, now=now)
        if room:
            db.add(
                OAuthPending(
                    key_hash=digest(key),
                    session_hash=digest(session_token),
                    payload=payload,
                    expires_at=now + ttl,
                )
            )
    if not room:
        raise PendingFull("too many authorisations are waiting")


def take_pending(key: str) -> tuple[str, dict[str, Any]] | None:
    """The request and its session's digest, once; None when absent or expired."""
    with session_scope() as db:
        row = _take(
            db,
            OAuthPending,
            OAuthPending.key_hash,
            digest(key),
            (OAuthPending.session_hash, OAuthPending.payload),
            time.time(),
        )
    return None if row is None else (row[0], dict(row[1] or {}))


def put_login(state: str, nonce: str, return_to: str, ttl: float) -> None:
    now = time.time()
    with session_scope() as db:
        room = _room(db, AuthPending, now=now)
        if room:
            db.add(
                AuthPending(
                    state_hash=digest(state),
                    nonce=nonce,
                    return_to=return_to,
                    expires_at=now + ttl,
                )
            )
    if not room:
        raise PendingFull("too many logins are waiting")


def take_login(state: str) -> tuple[str, str] | None:
    """``(nonce, return_to)`` of an issued state, once; None if unknown or old."""
    with session_scope() as db:
        row = _take(
            db,
            AuthPending,
            AuthPending.state_hash,
            digest(state),
            (AuthPending.nonce, AuthPending.return_to),
            time.time(),
        )
    return None if row is None else (row[0], row[1] or "")


def clear() -> None:
    """Every row, for tests."""
    _last_sweep.clear()
    with session_scope() as db:
        for model in (OAuthToken, OAuthCode, OAuthClient, OAuthPending, AuthPending):
            db.execute(delete(model))


__all__ = [
    "AuthPending",
    "OAuthClient",
    "OAuthPending",
    "PendingFull",
    "OAuthCode",
    "OAuthToken",
    "access_token",
    "client_secret_matches",
    "digest",
    "get_client",
    "grants",
    "issue_code",
    "issue_tokens",
    "put_login",
    "put_pending",
    "redeem_code",
    "revoke_client",
    "revoke_token",
    "rotate_refresh",
    "save_client",
    "take_login",
    "take_pending",
]
