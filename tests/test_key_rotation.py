"""Rotating the cluster key (#442). Runs on SQLite and, in the PostgreSQL job,
on PostgreSQL: the suite's database is whichever backend is configured."""

from __future__ import annotations

import socket
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import select

from spark_pulse import cluster, config_store, db, key_rotation, library_store
from spark_pulse.agent import ca_store
from spark_pulse.cli import main
from spark_pulse.tools import leadership
from tests.sealed_fixtures import check_under, seed

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def keys(tmp_path, monkeypatch):
    old = cluster.generate_key_file(tmp_path / "old.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(old))
    return old, tmp_path / "new.key"


def test_every_sealed_column_is_in_the_inventory():
    db._load_models()
    named = {
        (t.name, c.name)
        for t in db.Base.metadata.tables.values()
        for c in t.columns
        if "sealed" in c.name
    }
    covered = {(e.table, e.column) for e in key_rotation.SEALED_COLUMNS}
    # The library's ``content`` is sealed per kind, so its name does not say so.
    assert named <= covered, f"a sealed column is not rotated: {named - covered}"
    for table, column in covered:
        assert column in db.Base.metadata.tables[table].columns
    assert ("cluster_library_files", "content") in covered


def test_only_known_modules_call_seal():
    callers = {
        str(path.relative_to(REPO)).replace("\\", "/")
        for path in (REPO / "spark_pulse").rglob("*.py")
        if "cluster.seal(" in path.read_text()
    }
    assert callers <= key_rotation.SEAL_CALL_SITES, (
        f"{callers - key_rotation.SEAL_CALL_SITES} seals a value the rotation "
        "does not know: add its column to SEALED_COLUMNS"
    )


def test_a_rotation_reseals_every_column_and_leaves_the_ca_alone(keys):
    old_path, new_path = keys
    old = cluster.cluster_key()
    seeded = seed(old)
    new_path = cluster.generate_key_file(new_path)
    new = cluster._read_key(new_path)

    report = key_rotation.rotate(old, new, new_key_file=str(new_path))

    assert report.resealed == {
        "cluster_ca.key_sealed": 1,
        "issued_certificates.sealed": 1,
        "cluster_secrets.sealed": 1,
        "cluster_ssh_identity.private_sealed": 1,
        "cluster_library_files.content": 1,
    }
    check_under(new, seeded)
    with pytest.raises(cluster.SealError):
        ca_store.DbStore(key=old).load_or_create()
    # The keyed hash of a sealed library kind moved with the key.
    with db.session_scope() as session:
        digest = session.scalars(
            select(library_store.LibraryFileRow.sha256).where(
                library_store.LibraryFileRow.kind == library_store.REGISTRIES
            )
        ).one()
    import hashlib
    import hmac

    assert (
        digest
        == hmac.new(
            cluster.subkey("config-secrets", key=new), seeded["library"], hashlib.sha256
        ).hexdigest()
    )


def test_a_replica_on_the_old_key_is_told_where_the_new_one_is(keys):
    old_path, new_path = keys
    old = cluster.cluster_key()
    seed(old)
    new_path = cluster.generate_key_file(new_path)
    key_rotation.rotate(old, cluster._read_key(new_path), new_key_file=str(new_path))
    with pytest.raises(cluster.ClusterKeyError) as caught:
        config_store.DbConfigStore(key=old).load_secrets()
    message = str(caught.value)
    assert "rotated" in message
    assert str(new_path) in message
    assert cluster.CLUSTER_KEY_FILE_ENV in message


def test_a_value_that_does_not_open_stops_the_rotation_unchanged(keys):
    old_path, new_path = keys
    old = cluster.cluster_key()
    seeded = seed(old)
    with db.session_scope() as session:
        row = session.get(config_store.SecretRow, "secrets")
        row.sealed = row.sealed[:-4] + "AAAA"  # altered
    new_path = cluster.generate_key_file(new_path)
    with pytest.raises(key_rotation.RotationError, match="Nothing was changed"):
        key_rotation.rotate(old, cluster._read_key(new_path))
    # Everything else is still under the old key: the transaction rolled back.
    store = ca_store.DbStore(key=old)
    assert store.load_or_create().private_key_pem() == seeded["ca_key"]
    with db.session_scope() as session:
        assert session.get(db.Meta, cluster.ROTATION_KEY) is None


def test_rotating_to_the_same_key_is_refused(keys):
    old = cluster.cluster_key()
    with pytest.raises(key_rotation.RotationError, match="same"):
        key_rotation.rotate(old, old)


def _hold_lease(holder: str) -> None:
    with db.session_scope() as session:
        session.merge(
            leadership.ControlLease(
                name=leadership.LEASE_NAME,
                holder=holder,
                url="https://x.example",
                term=1,
                expires_at=time.time() + 600,
                agent_port=0,
            )
        )


def test_the_leader_check(keys):
    with pytest.raises(key_rotation.RotationError, match="no replica holds"):
        key_rotation.require_leader_host()
    key_rotation.require_leader_host(offline=True)
    _hold_lease("elsewhere-host:1:aa:bb")
    with pytest.raises(key_rotation.RotationError, match="not the leader"):
        key_rotation.require_leader_host()
    with pytest.raises(key_rotation.RotationError, match="--offline"):
        key_rotation.require_leader_host(offline=True)
    _hold_lease(f"{socket.gethostname()}:1:aa:bb")
    key_rotation.require_leader_host()


def test_the_command_rotates_on_the_leader_and_refuses_elsewhere(keys, monkeypatch):
    old_path, new_path = keys
    seeded = seed(cluster.cluster_key())
    ha = cluster.ha_configured()
    runner = CliRunner()
    if ha:
        _hold_lease("elsewhere-host:1:aa:bb")
        refused = runner.invoke(
            main, ["cluster", "key", "rotate", "--new", str(new_path)]
        )
        assert refused.exit_code == 1
        assert "not the leader" in refused.output
        assert not new_path.exists()
        _hold_lease(f"{socket.gethostname()}:1:aa:bb")
    result = runner.invoke(main, ["cluster", "key", "rotate", "--new", str(new_path)])
    assert result.exit_code == 0, result.output
    assert "5 values" in result.output
    assert new_path.exists()
    assert new_path.stat().st_mode & 0o777 == 0o600
    check_under(cluster._read_key(new_path), seeded)


def test_the_command_refuses_the_key_in_use(keys):
    old_path, _ = keys
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(old_path)]
    )
    assert result.exit_code == 1
    assert "in use" in result.output
