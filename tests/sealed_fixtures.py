"""One sealed value in every sealed column, and the check that they open (#442)."""

from __future__ import annotations

import datetime as dt
import time

from spark_pulse import cluster, config_store, db, library_store
from spark_pulse.agent import ca_store, ssh_store
from spark_pulse.agent import identity as ident


def seed(old_key: bytes) -> dict:
    """One sealed value in every sealed column, under ``old_key``."""
    from spark_pulse.agent.bootstrap_transport import generate_keypair

    store = ca_store.DbStore(key=old_key)
    authority = store.load_or_create()
    ca_key_pem = authority.private_key_pem()
    _key, cert = authority.issue_server_identity(dns_names=["x.example"])
    now = dt.datetime.now(dt.timezone.utc)
    store.record_issue(
        ident.IssuedCertificate(
            cert, now, now + dt.timedelta(days=1), "spiffe://spark-pulse/node/n1"
        ),
        "n1",
    )
    config_store.DbConfigStore(key=old_key).modify_secrets(
        lambda secrets: secrets.update(hf_token="hf_secret_value")
    )
    pair = generate_keypair("spark-pulse-control-plane")
    ssh_store._store_key(pair.private_openssh, pair.public_openssh, old_key)
    path = "registries.yaml"
    body = b"registries: [{name: r, token: tok}]\n"
    with db.session_scope() as session:
        session.add(
            library_store.LibraryFileRow(
                kind=library_store.REGISTRIES,
                path=path,
                content=library_store._encode(library_store.REGISTRIES, path, body),
                sha256=library_store._digest(library_store.REGISTRIES, body),
                updated_at=time.time(),
            )
        )
        session.add(
            library_store.LibraryFileRow(
                kind=library_store.CUSTOM_RECIPES,
                path="r.yaml",
                content=b"plain: true\n",
                sha256="x",
                updated_at=time.time(),
            )
        )
    return {
        "ca_key": ca_key_pem,
        "ca_cert": authority.certificate_pem,
        "serial": ca_store._serial_of(cert),
        "ssh_private": pair.private_openssh,
        "library": body,
    }


def check_under(key: bytes, seeded: dict) -> None:
    store = ca_store.DbStore(key=key)
    authority = store.load_or_create()
    assert authority.private_key_pem() == seeded["ca_key"]
    assert authority.certificate_pem == seeded["ca_cert"]
    assert store.issued(seeded["serial"])["node_id"] == "n1"
    assert (
        config_store.DbConfigStore(key=key).load_secrets()["hf_token"]
        == "hf_secret_value"
    )
    with db.session_scope() as session:
        ssh = session.get(ssh_store.SshKeyRow, "bootstrap")
        assert (
            cluster.unseal(
                "ssh-seal", ssh.private_sealed, ssh_store._key_aad(ssh.public), key=key
            )
            == seeded["ssh_private"]
        )
        row = session.get(
            library_store.LibraryFileRow, (library_store.REGISTRIES, "registries.yaml")
        )
        assert (
            cluster.unseal(
                "config-secrets",
                bytes(row.content).decode(),
                library_store._aad(row.kind, row.path),
                key=key,
            )
            == seeded["library"]
        )
