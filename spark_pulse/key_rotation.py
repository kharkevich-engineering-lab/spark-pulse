"""Rotating the cluster key (#442).

Every value the cluster key seals is listed in :data:`SEALED_COLUMNS`, the one
place. :func:`rotate` re-seals all of them under a new key in **one
transaction**, opens each result with the new key before that transaction
commits, and records the new key's name in ``meta`` in the same commit, so a
replica that is still reading with the old key says which key to point at
rather than failing as if the database were damaged.

What a rotation does not touch: the CA key and every node certificate (the CA
is only *re-sealed*; its key and certificate are the same bytes), and the
tables that never held a sealed value (OAuth stores SHA-256 digests, the proxy
MAC and the confirmation HMAC are derived on demand and stored nowhere).
``tests/test_key_rotation.py`` fails when a ``*sealed*`` column exists that
this list does not name, or when a module outside the known set calls
``cluster.seal``.

Real-only, like :mod:`spark_pulse.cluster`.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import logging
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import Table, select, text, update
from sqlalchemy.orm import Session

from spark_pulse import cluster, db

logger = logging.getLogger(__name__)

__all__ = [
    "SEALED_COLUMNS",
    "SEAL_CALL_SITES",
    "SealedColumn",
    "RotationReport",
    "RotationError",
    "rotate",
    "require_leader_host",
    "sealed_inventory",
]


class RotationError(RuntimeError):
    """The rotation cannot proceed or did not verify; nothing was changed."""


class _Row:
    """A mapping row with attribute access, for the aad and label callables."""

    def __init__(self, mapping):
        self.__dict__.update(dict(mapping))


@dataclass(frozen=True)
class SealedColumn:
    """One column that holds a sealed value."""

    table: str
    column: str
    purpose: str
    #: The row's authenticated data (what ``seal`` bound the value to).
    aad: Callable[[Any], bytes]
    #: Columns that depend on the key or the plaintext, rewritten with the value.
    companions: Callable[[Any, bytes, bytes], dict] | None = None
    #: Rows that are not sealed at all (a library kind kept in the clear).
    applies: Callable[[Any], bool] | None = None
    #: How the row is named in a report and in an error.
    label: Callable[[Any], str] = field(default=lambda row: "")
    #: Whether the stored value is bytes (``LargeBinary``) rather than text.
    binary: bool = False


def _ca_aad(row) -> bytes:
    from spark_pulse.agent import ca_store

    return ca_store._aad(row.cert_pem)


def _ssh_aad(row) -> bytes:
    from spark_pulse.agent import ssh_store

    return ssh_store._key_aad(row.public)


def _library_kinds() -> dict:
    from spark_pulse import library_store

    # Importing a tools module by name rebinds the package attribute to the real
    # module, which in simulation undoes the mock switch: put it back (what
    # ``db._load_models`` does for the same reason).
    package = importlib.import_module("spark_pulse.tools")
    bound = getattr(package, "oci_registry", None)
    importlib.import_module("spark_pulse.tools.oci_registry")
    if bound is not None:
        package.oci_registry = bound
    return library_store._KINDS


def _library_sealed(row) -> bool:
    kinds = _library_kinds()
    if row.kind not in kinds:
        raise RotationError(
            f"library rows of kind {row.kind!r} are not registered, so it cannot "
            "be known whether they are sealed; nothing was changed"
        )
    return bool(kinds[row.kind].sealed)


def _library_aad(row) -> bytes:
    from spark_pulse import library_store

    return library_store._aad(row.kind, row.path)


def _library_companions(row, plaintext: bytes, new_key: bytes) -> dict:
    # A sealed kind's ``sha256`` is a keyed hash: it moves with the key.
    from spark_pulse import library_store

    subkey = cluster.subkey(library_store._PURPOSE, key=new_key)
    return {"sha256": hmac.new(subkey, plaintext, hashlib.sha256).hexdigest()}


#: **The inventory.** Every column that holds a value sealed under the cluster
#: key. Add a row here when a store starts sealing a new column.
SEALED_COLUMNS: tuple[SealedColumn, ...] = (
    SealedColumn(
        "cluster_ca",
        "key_sealed",
        "ca-seal",
        _ca_aad,
        label=lambda r: f"the cluster CA {r.name}",
    ),
    SealedColumn(
        "issued_certificates",
        "sealed",
        "ca-seal",
        lambda r: r.serial.encode(),
        label=lambda r: f"certificate {r.serial}",
    ),
    SealedColumn(
        "cluster_secrets",
        "sealed",
        "config-secrets",
        lambda r: f"{r.name}:{r.version}".encode(),
        label=lambda r: f"the {r.name} settings row",
    ),
    SealedColumn(
        "cluster_ssh_identity",
        "private_sealed",
        "ssh-seal",
        _ssh_aad,
        label=lambda r: f"the SSH key {r.name}",
    ),
    SealedColumn(
        "cluster_library_files",
        "content",
        "config-secrets",
        _library_aad,
        companions=_library_companions,
        applies=_library_sealed,
        label=lambda r: f"library file {r.kind}/{r.path}",
        binary=True,
    ),
)

#: The modules allowed to call ``cluster.seal``: each is covered above.
SEAL_CALL_SITES = frozenset(
    {
        "spark_pulse/agent/ca_store.py",
        "spark_pulse/agent/ssh_store.py",
        "spark_pulse/config_store.py",
        "spark_pulse/library_store.py",
        "spark_pulse/key_rotation.py",
    }
)


@dataclass
class RotationReport:
    #: ``"table.column"`` to the number of values re-sealed.
    resealed: dict[str, int]
    old_key_id: str
    new_key_id: str

    @property
    def total(self) -> int:
        return sum(self.resealed.values())


def _table(name: str) -> Table:
    db._load_models()
    return db.Base.metadata.tables[name]


def sealed_inventory() -> dict[str, list[str]]:
    """``{table: [sealed columns]}`` from the registry, for tests and docs."""
    out: dict[str, list[str]] = {}
    for entry in SEALED_COLUMNS:
        out.setdefault(entry.table, []).append(entry.column)
    return out


def _text(value: Any, binary: bool) -> str:
    return bytes(value).decode() if binary else value


def _stored(value: str, binary: bool) -> Any:
    return value.encode() if binary else value


def _lock(session: Session) -> None:
    """Keep writers out for the transaction (PostgreSQL); SQLite's writer lock
    and the compare-and-set on each update cover the rest."""
    if session.get_bind().dialect.name != "postgresql":
        return
    for entry in SEALED_COLUMNS:
        session.execute(text(f'LOCK TABLE "{entry.table}" IN SHARE ROW EXCLUSIVE MODE'))


def _reseal_all(session: Session, old: bytes, new: bytes) -> dict[str, int]:
    counts: dict[str, int] = {}
    pending: list[tuple[SealedColumn, tuple, bytes, bytes]] = []
    for entry in SEALED_COLUMNS:
        table = _table(entry.table)
        done = 0
        for row in session.execute(select(table)).mappings().all():
            ns = _Row(row)
            if entry.applies is not None and not entry.applies(ns):
                continue
            current = row[entry.column]
            if current is None or len(current) == 0:
                continue  # an empty cell holds nothing sealed
            aad = entry.aad(ns)
            try:
                plaintext = cluster.unseal(
                    entry.purpose, _text(current, entry.binary), aad, key=old
                )
            except cluster.SealError as exc:
                raise RotationError(
                    f"{entry.label(ns)} ({entry.table}.{entry.column}) does not "
                    f"open with the current key: {exc} Nothing was changed."
                ) from exc
            sealed = cluster.seal(entry.purpose, plaintext, aad, key=new)
            if cluster.unseal(entry.purpose, sealed, aad, key=new) != plaintext:
                raise RotationError(f"{entry.label(ns)} did not round-trip")
            values = {entry.column: _stored(sealed, entry.binary)}
            if entry.companions is not None:
                values.update(entry.companions(ns, plaintext, new))
            keys = {c.name: row[c.name] for c in table.primary_key.columns}
            result = session.execute(
                update(table)
                .where(
                    *(table.c[k] == v for k, v in keys.items()),
                    table.c[entry.column] == current,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                raise RotationError(
                    f"{entry.label(ns)} changed while it was being re-sealed; "
                    "nothing was changed. Run the rotation again."
                )
            pending.append((entry, tuple(keys.values()), plaintext, aad))
            done += 1
        counts[f"{entry.table}.{entry.column}"] = done
    # Verify from the database, not from memory: every value, opened with the
    # new key and compared with what it held.
    for entry, key_values, plaintext, aad in pending:
        table = _table(entry.table)
        stored = session.execute(
            select(table.c[entry.column]).where(
                *(
                    table.c[c.name] == v
                    for c, v in zip(table.primary_key.columns, key_values)
                )
            )
        ).scalar_one()
        opened = cluster.unseal(
            entry.purpose, _text(stored, entry.binary), aad, key=new
        )
        if opened != plaintext:
            raise RotationError(
                f"{entry.table}.{entry.column} did not verify under the new key"
            )
    return counts


def rotate(old: bytes, new: bytes, *, new_key_file: str = "") -> RotationReport:
    """Re-seal everything under ``new`` in one transaction, verify, then record.

    Raises :class:`RotationError` (and changes nothing) when a value does not
    open with ``old`` or does not verify under ``new``.
    """
    if old == new:
        raise RotationError("the new key is the same as the current one")
    marker = json.dumps(
        {
            "key_id": cluster.key_id(new),
            "rotated_at": time.time(),
            "key_file": new_key_file,
        }
    )
    with db.session_scope() as session:
        _lock(session)
        counts = _reseal_all(session, old, new)
        session.merge(db.Meta(key=cluster.ROTATION_KEY, value=marker))
    logger.info("rotated the cluster key: %s", counts)
    return RotationReport(counts, cluster.key_id(old), cluster.key_id(new))


def require_leader_host(*, offline: bool = False) -> None:
    """Refuse unless this machine hosts the replica that leads (#442).

    The CLI is its own process, so it cannot hold the lease; it checks that the
    live lease names this host. With no live lease (every replica stopped) a
    rotation is safe only if the operator says so with ``offline``.
    """
    from spark_pulse.tools import leadership

    table = leadership.ControlLease.__table__
    with db.session_scope() as session:
        row = session.execute(
            select(
                table.c.holder,
                table.c.url,
                table.c.expires_at > leadership._db_now(session),
            ).where(table.c.name == leadership.LEASE_NAME)
        ).first()
    live = row is not None and bool(row[2])
    if not live:
        if offline:
            return
        raise RotationError(
            "no replica holds the lease, so nothing says this machine leads. "
            "Run this on the leader's machine while it is running, or stop every "
            "replica and pass --offline."
        )
    if offline:
        raise RotationError(
            f"--offline, but {row[0]} holds the lease: stop every replica first."
        )
    host = str(row[0]).split(":")[0]
    if host != socket.gethostname():
        raise RotationError(
            f"this machine ({socket.gethostname()}) is not the leader: {row[0]} "
            f"holds the lease{' at ' + row[1] if row[1] else ''}. Run the "
            f"rotation on {host}."
        )
