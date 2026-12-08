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
]

#: ``meta`` key set by the one-time import of the key and ``known_hosts``.
ADOPTED_KEY = "cluster.ssh_adopted"
_PURPOSE = "ssh-seal"
_KEY_ROW = "bootstrap"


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
    """0600 from creation, through a temporary file in the same directory."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)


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
    from spark_pulse.agent.bootstrap_transport import (
        generate_keypair,
        keypair_from_private_pem,
    )

    bootstrap = directory / "bootstrap"
    private_path = bootstrap / "id_ed25519"
    for _ in range(5):
        with db.session_scope() as session:
            row = session.get(SshKeyRow, _KEY_ROW)
            found = (row.public, row.private_sealed) if row is not None else None
        if found is not None:
            public, sealed = found
            private = cluster.unseal(_PURPOSE, sealed, _key_aad(public), key=key)
            _write_key_files(bootstrap, private, public)
            return private, public
        if private_path.exists():
            private = private_path.read_bytes()
            pub_path = bootstrap / "id_ed25519.pub"
            public = (
                pub_path.read_text().strip()
                if pub_path.exists()
                else keypair_from_private_pem(private).public_openssh
            )
            logger.info("importing this replica's bootstrap key into the database")
        else:
            pair = generate_keypair("spark-pulse-control-plane")
            private, public = pair.private_openssh, pair.public_openssh
            logger.info("created the control plane's bootstrap key in the database")
        _store_key(private, public, key)
    raise RuntimeError("could not create or read the control plane's bootstrap key")


def _write_key_files(bootstrap: Path, private: bytes, public: str) -> None:
    private_path = bootstrap / "id_ed25519"
    pub_path = bootstrap / "id_ed25519.pub"
    try:
        if (
            private_path.exists()
            and private_path.read_bytes() == private
            and (private_path.stat().st_mode & 0o777) == 0o600
            and pub_path.exists()
        ):
            return
    except OSError:
        pass
    bootstrap.mkdir(parents=True, exist_ok=True)
    bootstrap.chmod(0o700)
    _write_private(private_path, private)
    pub_path.write_text(public + "\n")


# -- host keys -----------------------------------------------------------------


def trust_row(pattern: str, entry: str) -> bool:
    """Record ``entry`` (``<algorithm> <base64>``) for ``pattern``.

    False when that exact key is recorded already. A different key for the same
    algorithm replaces it with a warning, as the file path does.
    """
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


def render_known_hosts(path: Path) -> int:
    """Write this replica's ``known_hosts`` from the rows: 0600, atomically."""
    lines = known_host_lines()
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
    if not cluster.ha_mode():
        return
    materialise_key(directory)
    render_known_hosts(known_hosts)


# -- the one-time import -------------------------------------------------------


def adopt_files(
    directory: Path, known_hosts: Path, *, key: bytes | None = None
) -> bool:
    """Import the key and ``known_hosts`` under this replica, once.

    True when it imported; False when the marker says it already did. The key is
    refused when the database holds a *different* one (nodes trust only one).
    """
    from spark_pulse.agent.bootstrap_transport import keypair_from_private_pem

    private_path = directory / "bootstrap" / "id_ed25519"
    pub_path = directory / "bootstrap" / "id_ed25519.pub"
    lines: list[tuple[str, str]] = []
    if known_hosts.exists():
        for line in known_hosts.read_text().splitlines():
            name, _, entry = line.strip().partition(" ")
            if name and not name.startswith("#") and " " in entry:
                lines.append((name, entry))
    private = private_path.read_bytes() if private_path.exists() else None
    public = ""
    if private is not None:
        public = (
            pub_path.read_text().strip()
            if pub_path.exists()
            else keypair_from_private_pem(private).public_openssh
        )
    now = time.time()
    with db.session_scope() as session:
        if not db.mark_done_within(session, ADOPTED_KEY, str(int(now))):
            return False
        if private is not None:
            existing = session.get(SshKeyRow, _KEY_ROW)
            if existing is not None and existing.public != public:
                raise cluster.ClusterKeyError(
                    "the database already holds a different bootstrap key; "
                    "importing this one would orphan the nodes that trust it"
                )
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
        for pattern, entry in lines:
            algorithm = entry.split(" ", 1)[0]
            if session.get(KnownHostRow, (pattern, algorithm)) is None:
                session.add(
                    KnownHostRow(
                        pattern=pattern,
                        algorithm=algorithm,
                        entry=entry,
                        updated_at=now,
                    )
                )
    return True
