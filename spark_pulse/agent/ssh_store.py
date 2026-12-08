"""The control plane's SSH identity and known hosts, shared across replicas (#310).

After a failover the new leader must hold the key every node already trusts
(its public half is in each node's ``authorized_keys``) and the host keys an
operator confirmed during bootstrap, or the doctor's SSH path, rsync
replication and a reinstall all fail. Outside HA mode (``cluster.ha_mode()``)
none of this runs: the files under the agent directory and
``~/.config/spark-pulse/ssh/known_hosts`` are the only copy, as before, and no
rows exist.

In HA mode the database is the source of truth and each replica's files are a
rendering of it:

* **The key pair** is one row; the private half is sealed under the cluster
  key's ``ssh-seal`` subkey (AES-GCM, bound to the public half), so a database
  dump alone cannot authenticate to a node. :func:`materialise_key` writes it
  to ``bootstrap/id_ed25519`` (0600) and ``.pub``, replacing a different local
  one. A first HA start on a replica that already has a key file imports *that*
  key rather than minting another, because that one is what nodes trust;
  ``spark-pulse cluster adopt-ca`` does the same explicitly, with the
  ``known_hosts``, once, recorded in ``meta``.
* **Host keys** are rows keyed by ``(host pattern, algorithm)``.
  :func:`render_known_hosts` writes the replica's file from them (0600, through
  a temporary file) at start and on acquiring the lease; only the leader opens
  SSH, so a standby need not follow each change.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path

from sqlalchemy import Float, String, Text, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db

logger = logging.getLogger(__name__)

__all__ = [
    "ADOPTED_KEY",
    "SshKeyRow",
    "KnownHostRow",
    "materialise_key",
    "trust_row",
    "known_host_lines",
    "render_known_hosts",
    "adopt_files",
    "check_adoptable",
    "import_known_hosts",
    "merge_file",
]

#: ``meta`` key set by the one-time import of the key and ``known_hosts``.
ADOPTED_KEY = "cluster.ssh_adopted"
#: ``meta`` key set once this cluster has taken an existing ``known_hosts`` file.
HOSTS_IMPORTED_KEY = "cluster.known_hosts_imported"
_PURPOSE = "ssh-seal"
_KEY_ROW = "bootstrap"
_DIFFERENT_KEY = (
    "the database already holds a different bootstrap key; "
    "importing this one would orphan the nodes that trust it"
)


class SshKeyRow(db.Base):
    """The control plane's bootstrap key: public in the clear, private sealed."""

    __tablename__ = "cluster_ssh_identity"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    public: Mapped[str] = mapped_column(Text, default="")
    private_sealed: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)


class KnownHostRow(db.Base):
    """One confirmed host key: ``pattern`` is the known_hosts hostname field."""

    __tablename__ = "cluster_known_hosts"

    pattern: Mapped[str] = mapped_column(String(300), primary_key=True)
    algorithm: Mapped[str] = mapped_column(String(64), primary_key=True)
    entry: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


# -- the key -------------------------------------------------------------------


def _key_aad(public: str) -> bytes:
    return _KEY_ROW.encode() + b"\0" + public.encode()


def _write_private(path: Path, data: bytes) -> None:
    """A private file: ``mkstemp`` beside it, 0600 before a byte is written,
    fsync, then an atomic replace."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class KeyMismatch(cluster.ClusterKeyError):
    """The private key does not parse, or its ``.pub`` is another key's."""


def _derive_public(private: bytes, pub_path: Path | None = None) -> str:
    """The public half, derived from the private key (never trusted from a file).

    Refuses a private key that does not parse and a ``.pub`` whose key differs.
    """
    from spark_pulse.agent.bootstrap_transport import keypair_from_private_pem

    try:
        public = keypair_from_private_pem(
            private, "spark-pulse-control-plane"
        ).public_openssh
    except Exception as exc:
        raise KeyMismatch(f"the bootstrap private key does not parse: {exc}") from exc
    if pub_path is not None and pub_path.exists():
        written = pub_path.read_text().split()[:2]
        if written != public.split()[:2]:
            raise KeyMismatch(
                f"{pub_path} is not the public half of the private key beside it; "
                "refusing to seal a key pair that disagrees with itself"
            )
    return public


def _store_key(private: bytes, public: str, key: bytes | None) -> bool:
    """Insert the key row; False when another replica's is there already."""
    sealed = cluster.seal(_PURPOSE, private, _key_aad(public), key=key)
    try:
        with db.session_scope() as session:
            if session.get(SshKeyRow, _KEY_ROW) is not None:
                return False
            session.add(
                SshKeyRow(
                    name=_KEY_ROW,
                    public=public,
                    private_sealed=sealed,
                    created_at=time.time(),
                )
            )
    except IntegrityError:
        return False
    return True


def materialise_key(directory: Path, *, key: bytes | None = None) -> tuple[bytes, str]:
    """The shared bootstrap key pair, written to ``<directory>/bootstrap``.

    ``directory`` is the agent directory. Returns ``(private_openssh, public)``.
    Reads the row; with none, imports this replica's own key file when it has
    one (the key nodes already trust) and otherwise generates a fresh pair. A
    local file that differs from the row is replaced: the row is the cluster's.
    """
    from spark_pulse.agent.bootstrap_transport import generate_keypair

    bootstrap = directory / "bootstrap"
    private_path = bootstrap / "id_ed25519"
    for _ in range(5):
        with db.session_scope() as session:
            row = session.get(SshKeyRow, _KEY_ROW)
            found = (row.public, row.private_sealed) if row is not None else None
        if found is not None:
            public, sealed = found
            private = _unsealed(public, sealed, key)
            _write_key_files(bootstrap, private, public)
            return private, public
        if private_path.exists():
            private = private_path.read_bytes()
            public = _derive_public(private, bootstrap / "id_ed25519.pub")
            logger.info("importing this replica's bootstrap key into the database")
        else:
            pair = generate_keypair("spark-pulse-control-plane")
            private, public = pair.private_openssh, pair.public_openssh
            logger.info("created the control plane's bootstrap key in the database")
        _store_key(private, public, key)
    raise RuntimeError("could not create or read the control plane's bootstrap key")


_cache: dict[tuple[str, str, bytes | None], bytes] = {}


def _unsealed(public: str, sealed: str, key: bytes | None) -> bytes:
    """The private half, unsealed once per process per row.

    Keyed by the row's public half, its sealed text and the key in use, so a
    changed row (a different key, a re-seal) is a different entry and the old
    one is dropped.
    """
    token = (public, sealed, key)
    cached = _cache.get(token)
    if cached is None:
        cached = cluster.unseal(_PURPOSE, sealed, _key_aad(public), key=key)
        _cache.clear()
        _cache[token] = cached
    return cached


def _write_key_files(bootstrap: Path, private: bytes, public: str) -> None:
    private_path = bootstrap / "id_ed25519"
    pub_path = bootstrap / "id_ed25519.pub"
    try:
        if (
            private_path.exists()
            and private_path.read_bytes() == private
            and (private_path.stat().st_mode & 0o777) == 0o600
            and pub_path.exists()
            and pub_path.read_text().strip() == public.strip()
        ):
            return
    except OSError:
        pass
    bootstrap.mkdir(parents=True, exist_ok=True)
    bootstrap.chmod(0o700)
    _keep_local_key(private_path, pub_path, private, public)
    _write_private(private_path, private)
    pub_path.write_text(public + "\n")


def fingerprint(public: str) -> str:
    """``SHA256:...`` of an OpenSSH public key line, as ``ssh-keygen -l`` shows."""
    import base64
    import hashlib

    try:
        blob = base64.b64decode(public.split()[1])
    except (IndexError, ValueError):
        return "unknown"
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"SHA256:{digest}"


def _keep_local_key(
    private_path: Path, pub_path: Path, shared_private: bytes, shared_public: str
) -> None:
    """Never overwrite a different local key without keeping it.

    The nodes may trust the local one (it is the key an install made before
    joining the cluster): it is moved to ``id_ed25519.local-<timestamp>``
    (0600, with its ``.pub``) so an operator can restore it, and the error
    names both fingerprints.
    """
    try:
        if not private_path.exists() or private_path.read_bytes() == shared_private:
            return
        stamp = int(time.time())
        kept = private_path.with_name(f"{private_path.name}.local-{stamp}")
        kept_pub = pub_path.with_name(f"{kept.name}.pub")
        try:
            local_public = _derive_public(private_path.read_bytes())
        except KeyMismatch:
            local_public = (
                pub_path.read_text().strip() if pub_path.exists() else "unknown"
            )
        os.replace(private_path, kept)
        os.chmod(kept, 0o600)
        kept_pub.write_text(local_public + "\n")
        os.chmod(kept_pub, 0o600)
    except OSError:
        logger.error(
            "could not set aside this replica's own bootstrap key before "
            "replacing it with the cluster's",
            exc_info=True,
        )
        raise
    logger.error(
        "this replica's bootstrap key (%s) differs from the cluster's (%s) and "
        "was replaced; it is kept as %s, restore it if the nodes trust it",
        fingerprint(local_public),
        fingerprint(shared_public),
        kept,
    )


# -- host keys -----------------------------------------------------------------


def trust_row(pattern: str, entry: str) -> bool:
    """Record ``entry`` (``<algorithm> <base64>``) for ``pattern``.

    False when that exact key is recorded already. A different key for the same
    algorithm replaces it with a warning, as the file path does.
    """
    # Another replica may record the same pattern at the same moment: read
    # what is there now (an identical key is a no-op, a different one is
    # replaced) and try again, a bounded number of times.
    return _retrying(lambda: _trust_row_once(pattern, entry))


RACE_RETRIES = 5


def _retrying(work):
    """``work()``, repeated while a concurrent insert makes it lose the race."""
    for attempt in range(RACE_RETRIES):
        try:
            return work()
        except IntegrityError:
            if attempt == RACE_RETRIES - 1:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def _trust_row_once(pattern: str, entry: str) -> bool:
    algorithm = entry.split(" ", 1)[0]
    with db.session_scope() as session:
        row = session.get(KnownHostRow, (pattern, algorithm))
        if row is not None:
            if row.entry == entry:
                return False
            logger.warning(
                "%s now offers a different %s host key; replacing the one "
                "recorded for it",
                pattern,
                algorithm,
            )
            row.entry = entry
            row.updated_at = time.time()
            return True
        session.add(
            KnownHostRow(
                pattern=pattern,
                algorithm=algorithm,
                entry=entry,
                updated_at=time.time(),
            )
        )
    return True


def known_host_lines() -> list[str]:
    with db.session_scope() as session:
        rows = session.execute(
            select(KnownHostRow.pattern, KnownHostRow.entry).order_by(
                KnownHostRow.pattern, KnownHostRow.algorithm
            )
        ).all()
    return [f"{pattern} {entry}" for pattern, entry in rows]


def _file_lines(path: Path) -> list[tuple[str, str]]:
    """``(pattern, entry)`` for each key line of an existing ``known_hosts``.

    Read strictly: an unreadable file raises, so an import that would have
    dropped it aborts instead of marking itself done.
    """
    if not path.exists():
        return []
    found = []
    for line in path.read_text().splitlines():
        name, _, entry = line.strip().partition(" ")
        if name and not name.startswith("#") and " " in entry:
            found.append((name, entry))
    return found


def _add_missing(session, lines: list[tuple[str, str]], now: float) -> int:
    """Insert the rows ``lines`` lack. A row another replica inserted a moment
    ago loses its savepoint, is re-read and counts as the duplicate it is."""
    added = 0
    for pattern, entry in lines:
        algorithm = entry.split(" ", 1)[0]
        if session.get(KnownHostRow, (pattern, algorithm)) is not None:
            continue
        try:
            with session.begin_nested():
                session.add(
                    KnownHostRow(
                        pattern=pattern,
                        algorithm=algorithm,
                        entry=entry,
                        updated_at=now,
                    )
                )
            added += 1
        except IntegrityError:
            session.expire_all()  # it is there now: not ours to add
    return added


def import_known_hosts(path: Path) -> int:
    """Take an existing file's keys into the rows, once per cluster.

    Runs before any render, so an install switching to HA keeps the host keys
    its operator already confirmed instead of having the file overwritten by an
    empty table.
    """
    lines = _file_lines(path)

    def run() -> int:
        with db.session_scope() as session:
            if not db.mark_done_within(
                session, HOSTS_IMPORTED_KEY, str(int(time.time()))
            ):
                return 0
            return _add_missing(session, lines, time.time())

    return _retrying(run)


def merge_file(path: Path) -> int:
    """Add the keys in this replica's file that the rows lack (never removes)."""
    lines = _file_lines(path)
    if not lines:
        return 0
    with db.session_scope() as session:
        return _add_missing(session, lines, time.time())


def render_known_hosts(path: Path) -> int:
    """Write this replica's ``known_hosts`` from the rows: 0600, atomically.

    The file's own keys are imported first, and a file with keys is never
    replaced by an empty table.
    """
    import_known_hosts(path)
    # Keys this replica's own file holds that the rows lack (another replica's
    # confirmations made while it was a standby) survive a lease gain.
    merge_file(path)
    lines = known_host_lines()
    if not lines and path.exists() and path.read_text().strip():
        logger.warning(
            "not rendering known_hosts over %s: the database has no rows", path
        )
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:  # pragma: no cover - a directory somebody else owns
        pass
    body = "\n".join(lines) + ("\n" if lines else "")
    _write_private(path, body.encode())
    return len(lines)


def sync_to_files(directory: Path, known_hosts: Path) -> None:
    """What a replica does at start and on acquiring the lease (HA only)."""
    key = cluster.ha_key()
    if key is None:
        return
    materialise_key(directory, key=key)
    render_known_hosts(known_hosts)


# -- the one-time import -------------------------------------------------------


def check_adoptable(
    directory: Path, known_hosts: Path
) -> tuple[bytes | None, str, list[tuple[str, str]]]:
    """Read what adoption would import and refuse a bad key, writing nothing.

    ``(private, public, known_host_lines)``; the private key is None when this
    replica has none. The CLI runs it before adopting the CA, so a broken key
    fails the whole command instead of leaving the CA half-adopted.
    """
    private_path = directory / "bootstrap" / "id_ed25519"
    pub_path = directory / "bootstrap" / "id_ed25519.pub"
    lines = _file_lines(known_hosts)
    private = private_path.read_bytes() if private_path.exists() else None
    public = _derive_public(private, pub_path) if private is not None else ""
    if private is not None:
        with db.session_scope() as session:
            existing = session.get(SshKeyRow, _KEY_ROW)
            held = existing.public if existing is not None else None
        if held is not None and held != public:
            raise cluster.ClusterKeyError(_DIFFERENT_KEY)
    return private, public, lines


def adopt_files(
    directory: Path, known_hosts: Path, *, key: bytes | None = None
) -> bool:
    """Import the key and ``known_hosts`` under this replica, once.

    True when it imported; False when the marker says it already did. The key is
    refused when the database holds a *different* one (nodes trust only one).
    """
    private, public, lines = check_adoptable(directory, known_hosts)
    if private is None and not lines:
        return False  # nothing to import: no marker, so a later adopt can run
    now = time.time()

    def run() -> bool:
        with db.session_scope() as session:
            if not db.mark_done_within(session, ADOPTED_KEY, str(int(now))):
                return False
            if private is not None:
                existing = session.get(SshKeyRow, _KEY_ROW)
                if existing is not None and existing.public != public:
                    raise cluster.ClusterKeyError(_DIFFERENT_KEY)
                if existing is None:
                    session.add(
                        SshKeyRow(
                            name=_KEY_ROW,
                            public=public,
                            private_sealed=cluster.seal(
                                _PURPOSE, private, _key_aad(public), key=key
                            ),
                            created_at=now,
                        )
                    )
            db.mark_done_within(session, HOSTS_IMPORTED_KEY, str(int(now)))
            _add_missing(session, lines, now)
        return True

    # A concurrent replica inserting the key rolls this transaction back; the
    # retry re-reads, finds the same key (a no-op) or a different one (refused).
    return _retrying(run)
