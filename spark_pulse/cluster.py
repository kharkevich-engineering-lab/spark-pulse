"""What it means to run as one of several control planes (#283).

**HA mode** is one predicate, :func:`ha_mode`: the database is PostgreSQL *and*
a cluster key is configured. Everything that only exists for replicas (the
shared CA, #284's lease, #292's sealed settings) reads it, so a colocated
install (SQLite, no key) never changes behaviour and creates no rows.

**The cluster key** is 32 random bytes in a file named by
``SPARK_PULSE_CLUSTER_KEY_FILE`` (``spark-pulse cluster key generate`` writes
one, 0600). It is given to every replica and is never in the database, so a
database dump alone cannot sign or unseal anything. Nothing uses the raw key:
every purpose gets its own HKDF-SHA256 subkey from :func:`subkey`, with a fixed
``info`` label, so a key recovered for one purpose (a proxy MAC, say) opens
none of the others.

Real-only, like every module that touches files or the database: it appears in
neither tools ``__init__``.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import logging
import os
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from spark_pulse import db

logger = logging.getLogger(__name__)

__all__ = [
    "CLUSTER_KEY_FILE_ENV",
    "KEY_BYTES",
    "PURPOSES",
    "ClusterKeyError",
    "ClusterKeyMissing",
    "SealError",
    "ha_mode",
    "ha_configured",
    "postgres_configured",
    "key_permission_warning",
    "key_configured",
    "key_file",
    "cluster_key",
    "ha_key",
    "generate_key_file",
    "subkey",
    "key_id",
    "forget_rotation_marker",
    "read_rotation_marker",
    "seal",
    "unseal",
    "ROTATION_KEY",
]

CLUSTER_KEY_FILE_ENV = "SPARK_PULSE_CLUSTER_KEY_FILE"
KEY_BYTES = 32
NONCE_BYTES = 12

#: What a subkey may be derived for. A purpose not named here is refused, so a
#: typo cannot quietly mint a key nothing else will ever derive again.
PURPOSES = (
    "ca-seal",  # #283: the CA key and issued-certificate metadata
    "proxy-mac",  # #285: the replica-to-replica header
    "confirmation",  # #316
    "config-secrets",  # #292
    "ssh-seal",  # #310
    "key-id",  # #442: names a key in the rotation marker, never seals anything
)

#: ``meta`` key naming the key the sealed values are under now (#442): a JSON
#: object ``{"key_id", "rotated_at", "key_file"}`` written in the rotation's
#: own transaction, so a replica still reading with the old key can say so.
ROTATION_KEY = "cluster.key_rotation"

_INFO_PREFIX = b"spark-pulse/cluster-key/v1/"
_SEAL_VERSION = "c1"


class ClusterKeyError(RuntimeError):
    """The cluster key is unusable: unreadable, malformed or the wrong one."""


class ClusterKeyMissing(ClusterKeyError):
    """No cluster key is configured where one is required."""


class SealError(ClusterKeyError):
    """A sealed value did not authenticate: wrong key, or it was altered."""


def key_file() -> Path | None:
    raw = os.environ.get(CLUSTER_KEY_FILE_ENV, "").strip()
    return Path(raw).expanduser() if raw else None


def key_configured() -> bool:
    return key_file() is not None


def postgres_configured() -> bool:
    """Whether the database is PostgreSQL: the one URL check."""
    return db.database_url().lower().startswith(("postgresql", "postgres"))


def ha_configured() -> bool:
    """PostgreSQL and a key *path*, without reading the key (#416).

    For sites that report or choose and must not crash on a broken key file: a
    status display, the registry's host note. Anything that reads or writes
    shared state asks :func:`ha_mode` instead, which raises on a key that
    cannot be used, so a replica whose key vanished stops rather than falling
    back to its local files.
    """
    return key_configured() and postgres_configured()


def ha_mode() -> bool:
    """PostgreSQL and a usable cluster key: the one switch for replica behaviour.

    ``ha_key() is not None``, so it raises :class:`ClusterKeyError` for a
    configured key that is missing, unreadable or malformed (the read is
    cached, so asking is cheap).
    """
    return ha_key() is not None


def key_permission_warning(path: Path | None = None) -> str | None:
    """A sentence when the key file can be read by its group or by others."""
    path = path or key_file()
    if path is None:
        return None
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return None
    if mode & 0o077:
        return (
            f"the cluster key {path} is readable by its group or others "
            f"(mode {mode:03o}); run `chmod 600 {path}`"
        )
    return None


#: path -> (raw file bytes, mode bits, key): the last good read of each key file.
_cache: dict[str, tuple[bytes, int, bytes]] = {}
#: path -> (raw file bytes, mode bits) the permission warning was last logged
#: for, kept apart from ``_cache`` because a key that fails validation is never
#: cached and would otherwise log the same warning on every call.
_warned: dict[str, tuple[bytes, int]] = {}


def ha_key() -> bytes | None:
    """The cluster key when this process is in HA mode, else ``None``.

    ``ha_mode()`` followed by ``cluster_key()`` is two reads of the
    environment (#403). This is one: the key file's path is read once, and
    that value decides both. No path, or no PostgreSQL, is not HA. A path with
    PostgreSQL is HA, and a key that is missing, unreadable or malformed then
    raises exactly as ``cluster_key()`` does: a replica whose key file vanished
    must stop, never fall back to its local files.
    """
    path = key_file()
    if path is None or not postgres_configured():
        return None
    return _read_key(path)


def cluster_key() -> bytes:
    """The 32 raw key bytes of the configured file (see :func:`_read_key`)."""
    path = key_file()
    if path is None:
        raise ClusterKeyMissing(
            f"{CLUSTER_KEY_FILE_ENV} is not set. Generate a key with "
            "`spark-pulse cluster key generate` and give the same file to "
            "every control plane."
        )
    return _read_key(path)


def _read_key(path: Path) -> bytes:
    """The key in ``path``, validated once per distinct content (#416).

    The file (44 bytes) is read on every call and the cache is keyed by what it
    holds, never by a timestamp: an in-place rewrite that leaves mtime and size
    alone still yields the new key, a vanished file raises even when it was
    cached, and a malformed one raises on every call (only good reads are
    cached). The content and the mode come from one open handle, so they are
    one version of the file. The permission warning is logged once per
    (content, mode), whether or not the content then validates.
    """
    name = str(path)
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
            mode = os.fstat(handle.fileno()).st_mode & 0o777
    except OSError as exc:
        _cache.pop(name, None)
        _warned.pop(name, None)
        raise ClusterKeyError(f"cannot read the cluster key {path}: {exc}") from exc
    cached = _cache.get(name)
    if cached is not None and cached[0] == raw and cached[1] == mode:
        return cached[2]
    if mode & 0o077:
        if _warned.get(name) != (raw, mode):
            _warned[name] = (raw, mode)
            warning = key_permission_warning(path)
            if warning:
                logger.warning(warning)
    else:
        _warned.pop(name, None)  # a later loosening warns again
    try:
        key = base64.b64decode(raw.decode().strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ClusterKeyError(f"{path} is not base64 ({exc})") from exc
    if len(key) != KEY_BYTES:
        raise ClusterKeyError(
            f"{path} decodes to {len(key)} bytes; the cluster key is {KEY_BYTES}"
        )
    _cache[name] = (raw, mode, key)
    return key


def generate_key_file(path: Path | str, *, force: bool = False) -> Path:
    """Write a fresh key to ``path``, 0600 from creation.

    Without ``force`` the file is created exclusively, so an existing key is
    never touched (and two racing generators cannot both win). With it the new
    key is written to a private temporary file in the same directory and
    renamed over the old one, so a crash leaves one whole key, never half.
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = base64.b64encode(secrets.token_bytes(KEY_BYTES)) + b"\n"
    if not force:
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise FileExistsError(
                f"{path} exists; replacing the cluster key makes every sealed row "
                "unreadable. Pass --force only if that is what you want."
            ) from None
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return path
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return path


def subkey(purpose: str, *, key: bytes | None = None) -> bytes:
    """A 32-byte subkey for ``purpose``: HKDF-SHA256, a fixed ``info`` label."""
    if purpose not in PURPOSES:
        raise ValueError(f"unknown cluster-key purpose {purpose!r}; one of {PURPOSES}")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_BYTES,
        salt=None,
        info=_INFO_PREFIX + purpose.encode(),
    ).derive(key if key is not None else cluster_key())


def key_id(key: bytes | None = None) -> str:
    """A short public name for a key, from its own ``key-id`` subkey.

    Recorded in the rotation marker so a replica can tell whether the key it
    holds is the one the cluster rotated to. It reveals nothing of the key or
    of any sealing subkey.
    """
    return hashlib.sha256(subkey("key-id", key=key)).hexdigest()[:16]


MARKER_READ_SECONDS = 1.0
MARKER_CACHE_SECONDS = 5.0

_UNREAD = object()
# database URL -> (monotonic time read, marker or None). Only successful reads
# are kept: "no marker row" is an answer, "could not ask" is not.
_marker_cache: dict[str, tuple[float, dict | None]] = {}


def _fetch_marker(timeout: float) -> object:
    """The marker, None when there is no row, or ``_UNREAD`` when it could not be read.

    Read on a worker thread and waited for at most ``timeout``: this is called
    from inside ``seal``/``unseal``, which run within a caller's transaction, so
    it must neither use that thread's session nor wait on a stuck database.
    """
    box: list[object] = [_UNREAD]

    def work() -> None:
        try:
            with db.session_scope() as session:
                raw = session.get(db.Meta, ROTATION_KEY)
                box[0] = json.loads(raw.value) if raw is not None else None
        except Exception:  # noqa: BLE001 - reported as unread
            box[0] = _UNREAD

    import threading

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    return box[0]


def read_rotation_marker(timeout: float = MARKER_READ_SECONDS) -> dict | None:
    """The rotation marker in ``meta``, or None (none, or it could not be read)."""
    marker = _fetch_marker(timeout)
    return None if marker is _UNREAD else marker  # type: ignore[return-value]


def forget_rotation_marker() -> None:
    """Drop the cached marker, so the next seal reads it again (after a rotation)."""
    _marker_cache.clear()


def _cached_marker() -> dict | None:
    """The marker as the seal guard reads it: cached for a short while, failing closed.

    A read that fails or times out falls back to the last marker this process
    read from this database. With none, and a cluster where a rotation could
    have happened on another replica (HA), the seal is refused rather than let
    through: a stale-key seal is unreadable by every reader on the new key.
    """
    import time

    url = db.database_url()
    now = time.monotonic()
    hit = _marker_cache.get(url)
    if hit is not None and now - hit[0] < MARKER_CACHE_SECONDS:
        return hit[1]
    marker = _fetch_marker(MARKER_READ_SECONDS)
    if marker is not _UNREAD:
        _marker_cache[url] = (now, marker)  # type: ignore[assignment]
        return marker  # type: ignore[return-value]
    if hit is not None:
        logger.warning("could not read the key-rotation marker; using the last one")
        return hit[1]
    if ha_configured():
        raise ClusterKeyError(
            "refusing to seal: the key-rotation marker could not be read from "
            "the database, so this replica cannot tell whether the cluster key "
            "was rotated away from the one it holds. Retry once the database "
            "answers."
        )
    logger.warning("could not read the key-rotation marker; sealing anyway")
    return None


def _rotation_hint(key: bytes | None, marker: dict | None = None) -> str:
    """What to say when a sealed value fails and the cluster was rotated."""
    try:
        if marker is None:
            marker = read_rotation_marker()
        if not marker or marker.get("key_id") == key_id(key):
            return ""
        when = dt.datetime.fromtimestamp(
            float(marker.get("rotated_at", 0)), dt.timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        target = marker.get("key_file") or "the new key file"
        return (
            f" The cluster key was rotated on {when}: this process still reads "
            f"with the old key. Point {CLUSTER_KEY_FILE_ENV} at the new key "
            f"({target}) and restart this control plane."
        )
    except Exception:  # noqa: BLE001 - a hint must never mask the real error
        return ""


def _refuse_stale_key(key: bytes | None) -> None:
    """After a rotation, nothing may be sealed under any other key (#442).

    A replica that has not restarted would otherwise seal a renewed certificate
    or a saved secret under the old key and the next reader would find it
    unreadable. Failing loudly here is the point.
    """
    # Revisit if seal volume grows (#467): with the 5s cache cold this is one
    # marker read per seal, which is fine for today's callers (certificate
    # renewal, settings saves) but would want batching for bulk sealing.
    marker = _cached_marker()
    if not marker or marker.get("key_id") == key_id(key):
        return
    hint = _rotation_hint(key, marker)
    if hint:
        raise ClusterKeyError(
            "refusing to seal under a key the cluster has been rotated away from."
            + hint
        )


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _ad(purpose: str, aad: bytes) -> bytes:
    return purpose.encode() + b"\0" + aad


def seal(
    purpose: str,
    plaintext: bytes,
    aad: bytes = b"",
    *,
    key: bytes | None = None,
    guard: bool = True,
) -> str:
    """AES-256-GCM under ``subkey(purpose)``. ``aad`` binds the value to its row.

    The stored form is ``c1.<nonce>.<ciphertext+tag>``. The purpose and ``aad``
    are authenticated, so a sealed value copied onto another row, or another
    purpose, fails instead of decrypting.
    """
    if guard:
        _refuse_stale_key(key)
    nonce = os.urandom(NONCE_BYTES)
    ct = AESGCM(subkey(purpose, key=key)).encrypt(nonce, plaintext, _ad(purpose, aad))
    return ".".join((_SEAL_VERSION, _b64(nonce), _b64(ct)))


def unseal(
    purpose: str,
    sealed: str,
    aad: bytes = b"",
    *,
    key: bytes | None = None,
    hint: bool = True,
) -> bytes:
    parts = sealed.split(".")
    if len(parts) != 3 or parts[0] != _SEAL_VERSION:
        raise SealError("not a sealed value this build understands")
    try:
        nonce, ct = _unb64(parts[1]), _unb64(parts[2])
    except (binascii.Error, ValueError) as exc:
        raise SealError("the sealed value is corrupt") from exc
    if len(nonce) != NONCE_BYTES:
        raise SealError("the sealed value is corrupt (nonce length)")
    try:
        return AESGCM(subkey(purpose, key=key)).decrypt(nonce, ct, _ad(purpose, aad))
    except InvalidTag as exc:
        raise SealError(
            "a sealed value failed authentication: this is not the cluster key "
            "it was sealed with, or the row was altered."
            + (_rotation_hint(key) if hint else "")
        ) from exc
