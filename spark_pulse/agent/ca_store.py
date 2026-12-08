"""Where the cluster CA lives: files by default, the database in HA mode (#283).

Every replica of a control plane must verify the same enrolment ledger and
trust bundle, and the leader must be able to issue and renew node
certificates, so the CA key cannot be a file on one machine. Two stores, one
interface (:class:`CertificateStore`), chosen by :func:`store_for` from
``cluster.ha_mode()``:

* :class:`FileStore` — today's behaviour, unchanged: ``ca/ca.key`` and
  ``ca/ca.crt`` under the agent directory. It creates no database rows.
* :class:`DbStore` — the CA key and the issued-certificate metadata sealed
  with AES-GCM under the cluster key's ``ca-seal`` subkey. A database dump
  without the key cannot sign; a wrong key refuses to start; a tampered row
  fails authentication rather than yielding a different CA.

**Who signs what.** Each replica signs its *own listener certificate* at start
(``ControlPlaneServer`` does, from whatever CA this store returns), with its
own addresses as SANs, so a standby can answer ``NotLeader`` over TLS. Only
*node* certificates are the leader's: ``Enroll`` and ``Renew`` against a
standby answer ``NotLeader`` (``servicer.EnrollmentServicer``).

**Adoption.** ``spark-pulse cluster adopt-ca`` imports an existing file CA once
(:func:`adopt_file_ca`), recorded in ``meta`` like the JSON imports so that
deleting the row later does not re-import it. A fresh CA would orphan every
enrolled node, so a database start that finds an unadopted file CA beside it
refuses rather than minting one.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from pathlib import Path
from typing import Protocol

from cryptography import x509
from sqlalchemy import Float, String, Text, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db
from spark_pulse.agent import identity as ident

logger = logging.getLogger(__name__)

__all__ = [
    "CertificateStore",
    "FileStore",
    "DbStore",
    "AdoptRefused",
    "UnadoptedCaError",
    "CaMissingError",
    "store_for",
    "adopt_file_ca",
    "ADOPTED_KEY",
]

#: ``meta`` key set by the one-time adoption of a file CA.
ADOPTED_KEY = "cluster.ca_adopted"
_CA_ROW = "ca"
_PURPOSE = "ca-seal"

#: How long an issuance row is kept after its certificate expired. The rows are
#: an audit trail, not something anything reads on a hot path, so they are
#: pruned on write rather than growing for the life of the cluster.
ISSUED_RETENTION_SECONDS = 30 * 86400


class CaRow(db.Base):
    """The cluster CA: its certificate in the clear, its key sealed."""

    __tablename__ = "cluster_ca"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    cert_pem: Mapped[str] = mapped_column(Text, default="")
    key_sealed: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[float] = mapped_column(Float, default=0.0)


class IssuedCertificateRow(db.Base):
    """One node certificate the leader signed. The metadata is sealed."""

    __tablename__ = "issued_certificates"

    serial: Mapped[str] = mapped_column(String(64), primary_key=True)
    node_id: Mapped[str] = mapped_column(String(128), index=True, default="")
    not_after: Mapped[float] = mapped_column(Float, default=0.0)
    sealed: Mapped[str] = mapped_column(Text, default="")


class AdoptRefused(RuntimeError):
    """The file CA cannot be adopted into this database."""


class CaMissingError(RuntimeError):
    """The CA was adopted into this database and its row has since vanished."""


class UnadoptedCaError(RuntimeError):
    """A file CA exists beside a database that holds none."""


class CertificateStore(Protocol):
    def load_or_create(self) -> ident.CertificateAuthority: ...


class FileStore:
    """The default: the CA as files, exactly as before."""

    def __init__(self, directory: Path | str):
        self.directory = Path(directory)

    def load_or_create(self) -> ident.CertificateAuthority:
        return ident.CertificateAuthority.load_or_create(self.directory)


def _file_ca_present(directory: Path) -> bool:
    return (directory / "ca.key").exists() and (directory / "ca.crt").exists()


def _aad(cert_pem: str) -> bytes:
    # The certificate is bound in, so a row whose public half was swapped fails.
    return _CA_ROW.encode() + b"\0" + cert_pem.encode()


def _serial_of(cert_pem: bytes) -> str:
    return format(x509.load_pem_x509_certificate(cert_pem).serial_number, "x")


class DbStore:
    """The CA sealed in the database under the cluster key."""

    def __init__(
        self, directory: Path | str | None = None, *, key: bytes | None = None
    ):
        #: The local file location, consulted only to refuse minting a new CA
        #: over an existing file one.
        self.directory = Path(directory) if directory is not None else None
        self._key = key

    @property
    def key(self) -> bytes:
        return self._key if self._key is not None else cluster.cluster_key()

    def _seal_key(self, authority: ident.CertificateAuthority) -> tuple[str, str]:
        cert_pem = authority.certificate_pem.decode()
        sealed = cluster.seal(
            _PURPOSE, authority.private_key_pem(), _aad(cert_pem), key=self.key
        )
        return cert_pem, sealed

    def _open(self, row: CaRow) -> ident.CertificateAuthority:
        key_pem = cluster.unseal(
            _PURPOSE, row.key_sealed, _aad(row.cert_pem), key=self.key
        )
        authority = ident.CertificateAuthority.from_pem(key_pem, row.cert_pem.encode())
        authority.recorder = self.record_issue
        return authority

    def load_or_create(self) -> ident.CertificateAuthority:
        for _ in range(5):
            with db.session_scope() as session:
                row = session.get(CaRow, _CA_ROW)
                if row is not None:
                    return self._open(row)
            if db.is_done(ADOPTED_KEY):
                raise CaMissingError(
                    "this database records that the cluster CA was adopted, but "
                    "the cluster_ca row is gone. Minting another CA would orphan "
                    "every enrolled node: restore the row from a backup."
                )
            if (
                self.directory is not None
                and _file_ca_present(self.directory)
                and not db.is_done(ADOPTED_KEY)
            ):
                raise UnadoptedCaError(
                    f"{self.directory} holds a CA that this database does not. "
                    "Minting another would orphan every enrolled node: run "
                    "`spark-pulse cluster adopt-ca` once, on the replica that "
                    "holds it."
                )
            authority = ident.CertificateAuthority.create()
            cert_pem, sealed = self._seal_key(authority)
            try:
                with db.session_scope() as session:
                    session.add(
                        CaRow(
                            name=_CA_ROW,
                            cert_pem=cert_pem,
                            key_sealed=sealed,
                            created_at=time.time(),
                        )
                    )
            except IntegrityError:
                continue  # another replica created it first: read theirs
            authority.recorder = self.record_issue
            logger.info("created the cluster CA in the database")
            return authority
        raise RuntimeError("could not create or read the cluster CA")

    def record_issue(self, issued: ident.IssuedCertificate, node_id: str) -> None:
        """Keep the issuance beside the CA: sealed metadata, a few clear columns."""
        serial = _serial_of(issued.certificate_pem)
        meta = json.dumps(
            {
                "node_id": node_id,
                "spiffe_id": issued.spiffe_id,
                "fingerprint": ident.public_key_fingerprint(issued.certificate_pem),
                "not_before": issued.not_before.timestamp(),
                "not_after": issued.not_after.timestamp(),
                "issued_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
        )
        sealed = cluster.seal(_PURPOSE, meta.encode(), serial.encode(), key=self.key)
        with db.session_scope() as session:
            if session.get(IssuedCertificateRow, serial) is not None:
                return  # recorded already: a retry after a lost answer
            session.execute(
                delete(IssuedCertificateRow).where(
                    IssuedCertificateRow.not_after
                    < time.time() - ISSUED_RETENTION_SECONDS
                )
            )
            session.add(
                IssuedCertificateRow(
                    serial=serial,
                    node_id=node_id,
                    not_after=issued.not_after.timestamp(),
                    sealed=sealed,
                )
            )

    def issued(self, serial: str) -> dict:
        """The opened metadata of one issuance (tests, and an audit later)."""
        with db.session_scope() as session:
            row = session.get(IssuedCertificateRow, serial)
            if row is None:
                raise KeyError(serial)
            sealed = row.sealed
        return json.loads(
            cluster.unseal(_PURPOSE, sealed, serial.encode(), key=self.key)
        )


def store_for(directory: Path | str) -> CertificateStore:
    """The store for this process: the database in HA mode, files otherwise.

    ``directory`` is the CA's own directory (``<agent dir>/ca``). A database
    that already holds a sealed CA but no key to open it is refused rather
    than quietly falling back to a different, file CA.
    """
    key = cluster.ha_key()
    if key is not None:
        return DbStore(directory, key=key)
    if cluster.postgres_configured():
        with db.session_scope() as session:
            if session.get(CaRow, _CA_ROW) is not None:
                raise cluster.ClusterKeyMissing(
                    f"this database holds a sealed cluster CA; set "
                    f"{cluster.CLUSTER_KEY_FILE_ENV} to the key it was sealed with"
                )
    return FileStore(directory)


def adopt_file_ca(directory: Path | str, *, key: bytes | None = None) -> bool:
    """Import the file CA under ``directory`` into the database, once.

    Returns True when it imported and False when it already had (the marker
    is in ``meta``, so removing the row later does not bring it back). Refuses
    when the database already holds a *different* CA.
    """
    directory = Path(directory)
    if not _file_ca_present(directory):
        raise AdoptRefused(f"no CA in {directory} (expected ca.key and ca.crt)")
    authority = ident.CertificateAuthority.load_or_create(directory)
    store = DbStore(directory, key=key)
    cert_pem, sealed = store._seal_key(authority)
    cluster_id = authority.cluster_id
    try:
        return _adopt_once(cert_pem, sealed, cluster_id)
    except IntegrityError:
        # Another replica adopted at the same moment: read what it wrote.
        with db.session_scope() as session:
            existing = session.get(CaRow, _CA_ROW)
            if existing is not None and existing.cert_pem == cert_pem:
                return False
        raise AdoptRefused(
            "the database already holds a different CA; adopting this one "
            "would orphan the nodes enrolled under it"
        ) from None


def _adopt_once(cert_pem: str, sealed: str, cluster_id: str) -> bool:
    with db.session_scope() as session:
        if session.get(db.Meta, ADOPTED_KEY) is not None:
            return False
        existing = session.get(CaRow, _CA_ROW)
        if existing is not None:
            if existing.cert_pem != cert_pem:
                raise AdoptRefused(
                    "the database already holds a different CA; adopting this one "
                    "would orphan the nodes enrolled under it"
                )
            db.mark_done_within(session, ADOPTED_KEY, cluster_id)
            return False
        db.mark_done_within(session, ADOPTED_KEY, cluster_id)
        session.add(
            CaRow(
                name=_CA_ROW,
                cert_pem=cert_pem,
                key_sealed=sealed,
                created_at=time.time(),
            )
        )
    return True
