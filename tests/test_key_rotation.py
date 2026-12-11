"""Rotating the cluster key (#442). Runs on SQLite and, in the PostgreSQL job,
on PostgreSQL: the suite's database is whichever backend is configured."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import select, text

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
    yield old, tmp_path / "new.key"
    # A shared PostgreSQL outlives the test: leave no row sealed under a key
    # that is about to go, for the fixtures that tear down after this one.
    from sqlalchemy import delete

    with db.session_scope() as session:
        for entry in key_rotation.SEALED_COLUMNS:
            session.execute(delete(db.Base.metadata.tables[entry.table]))
        session.execute(delete(db.Meta).where(db.Meta.key == cluster.ROTATION_KEY))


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


def _hold_lease(holder: str, url: str) -> None:
    with db.session_scope() as session:
        session.merge(
            leadership.ControlLease(
                name=leadership.LEASE_NAME,
                holder=holder,
                url=url,
                term=1,
                expires_at=time.time() + 600,
                agent_port=0,
            )
        )


@pytest.mark.parametrize(
    "holder",
    [
        "cp1.internal.example.com:12:aa:bb",  # an FQDN
        "fe80::1%eth0:12:aa:bb",  # an IPv6 address, colons and all
        "same-host:12:aa:bb",
    ],
)
def test_the_leader_is_found_by_its_advertise_address_not_its_holder_id(
    keys, monkeypatch, holder
):
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://r1.example")
    with pytest.raises(key_rotation.RotationError, match="no replica holds"):
        key_rotation.require_leader_host()
    key_rotation.require_leader_host(offline=True)
    _hold_lease(holder, "https://r2.example")
    with pytest.raises(key_rotation.RotationError, match="not the leader"):
        key_rotation.require_leader_host()
    with pytest.raises(key_rotation.RotationError, match="--offline"):
        key_rotation.require_leader_host(offline=True)
    _hold_lease(holder, "https://R1.example/")
    key_rotation.require_leader_host()


def test_two_replicas_on_one_host_are_told_apart(keys, monkeypatch):
    """Same hostname in the holder id, different addresses: only the replica
    whose advertise address is the lease's may rotate."""
    _hold_lease("same-host:1:aa:bb", "https://r1.example")
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://r2.example")
    with pytest.raises(key_rotation.RotationError, match="not the leader"):
        key_rotation.require_leader_host()
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://r1.example")
    key_rotation.require_leader_host()


def test_without_an_advertise_address_the_leader_cannot_be_matched(keys, monkeypatch):
    monkeypatch.delenv("SPARK_PULSE_ADVERTISE_URL", raising=False)
    _hold_lease("h:1:aa:bb", "https://r1.example")
    with pytest.raises(key_rotation.RotationError, match="advertise address"):
        key_rotation.require_leader_host()


def test_the_command_rotates_on_the_leader_and_refuses_elsewhere(keys, monkeypatch):
    old_path, new_path = keys
    seeded = seed(cluster.cluster_key())
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://r1.example")
    runner = CliRunner()
    if cluster.ha_configured():
        _hold_lease("h:1:aa:bb", "https://r2.example")
        refused = runner.invoke(
            main, ["cluster", "key", "rotate", "--new", str(new_path)]
        )
        assert refused.exit_code == 1
        assert "not the leader" in refused.output
        assert not new_path.exists()  # a refusal leaves no key behind
        _hold_lease("h:1:aa:bb", "https://r1.example")
    result = runner.invoke(main, ["cluster", "key", "rotate", "--new", str(new_path)])
    assert result.exit_code == 0, result.output
    assert "5 values" in result.output
    # What the operator must do is said before the details.
    assert result.output.index("restart each one") < result.output.index("re-sealed")
    assert new_path.exists()
    assert new_path.stat().st_mode & 0o777 == 0o600
    check_under(cluster._read_key(new_path), seeded)


def test_a_failed_rotation_removes_the_key_file_it_created(keys, monkeypatch):
    old_path, new_path = keys
    seed(cluster.cluster_key())
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://r1.example")
    if cluster.ha_configured():
        _hold_lease("h:1:aa:bb", "https://r1.example")
    with db.session_scope() as session:
        row = session.get(config_store.SecretRow, "secrets")
        row.sealed = row.sealed[:-4] + "AAAA"
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(new_path)]
    )
    assert result.exit_code == 1 and "Refusing" in result.output
    assert not new_path.exists()


def test_a_database_error_is_a_clean_refusal(keys, monkeypatch):
    from sqlalchemy.exc import OperationalError

    old_path, new_path = keys
    monkeypatch.setattr(
        key_rotation,
        "rotate",
        lambda *a, **k: (_ for _ in ()).throw(
            OperationalError("x", {}, Exception("down"))
        ),
    )
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(new_path)]
    )
    assert result.exit_code == 1 and "Refusing" in result.output
    assert "Traceback" not in result.output
    assert not new_path.exists()


def test_after_the_commit_a_write_under_the_old_key_is_refused(keys):
    """A replica that has not restarted cannot seal under the old key and lose
    the write: it is refused, naming the new key."""
    old_path, new_path = keys
    old = cluster.cluster_key()
    seeded = seed(old)
    new_path = cluster.generate_key_file(new_path)
    new = cluster._read_key(new_path)
    key_rotation.rotate(old, new, new_key_file=str(new_path))

    with pytest.raises(cluster.ClusterKeyError, match="refusing to seal") as caught:
        cluster.seal("config-secrets", b"late write", b"aad", key=old)
    assert str(new_path) in str(caught.value)
    with pytest.raises(cluster.ClusterKeyError, match="rotated"):
        config_store.DbConfigStore(key=old).modify_secrets(
            lambda secrets: secrets.update(hf_token="lost")
        )
    # The new key still seals, and nothing the old key tried landed.
    cluster.seal("config-secrets", b"ok", b"aad", key=new)
    check_under(new, seeded)


def test_a_second_rotation_is_not_blocked_by_the_first_marker(keys, tmp_path):
    old_path, new_path = keys
    old = cluster.cluster_key()
    seeded = seed(old)
    second = cluster._read_key(cluster.generate_key_file(new_path))
    key_rotation.rotate(old, second, new_key_file=str(new_path))
    third = cluster._read_key(cluster.generate_key_file(tmp_path / "third.key"))
    key_rotation.rotate(second, third, new_key_file=str(tmp_path / "third.key"))
    check_under(third, seeded)


def test_the_startup_sweep_names_a_row_the_key_cannot_open(keys):
    old = cluster.cluster_key()
    seed(old)
    assert key_rotation.sweep(old) == []
    other = b"\x07" * 32
    bad = key_rotation.sweep(other)
    assert any("cluster CA" in label for label in bad)
    assert any("SSH key" in label for label in bad)


def test_an_unregistered_library_kind_is_resealed_if_it_opens_and_kept_if_not(keys):
    old = cluster.cluster_key()
    seed(old)
    sealed = cluster.seal(
        "config-secrets", b"mystery", library_store._aad("mystery", "a.yaml"), key=old
    )
    with db.session_scope() as session:
        for path, content in (
            ("a.yaml", sealed.encode()),
            ("b.yaml", b"not sealed at all"),
        ):
            session.add(
                library_store.LibraryFileRow(
                    kind="mystery",
                    path=path,
                    content=content,
                    sha256="x",
                    updated_at=1.0,
                )
            )
    new_path = keys[1]
    new = cluster._read_key(cluster.generate_key_file(new_path))
    with pytest.raises(key_rotation.RotationError, match="cluster_library_files: 1"):
        key_rotation.rotate(old, new, new_key_file=str(new_path))
    report = key_rotation.rotate(
        old, new, new_key_file=str(new_path), accept_unreadable=True
    )
    assert report.resealed["cluster_library_files.content"] == 2  # registries + a.yaml
    assert report.unreadable == ["library file mystery/b.yaml"]
    assert report.unreadable_counts == {"cluster_library_files": 1}
    with db.session_scope() as session:
        a = session.get(library_store.LibraryFileRow, ("mystery", "a.yaml"))
        b = session.get(library_store.LibraryFileRow, ("mystery", "b.yaml"))
        assert (
            cluster.unseal(
                "config-secrets",
                bytes(a.content).decode(),
                library_store._aad("mystery", "a.yaml"),
                key=new,
            )
            == b"mystery"
        )
        assert bytes(b.content) == b"not sealed at all"


def test_the_command_refuses_the_key_in_use(keys):
    old_path, _ = keys
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(old_path)]
    )
    assert result.exit_code == 1
    assert "in use" in result.output


def test_a_database_error_after_the_commit_keeps_the_new_key(keys, monkeypatch):
    """The commit landed and the acknowledgement was lost: the key is the only
    one that opens the database now, so it is kept and the operator is told."""
    from sqlalchemy.exc import OperationalError

    old_path, new_path = keys
    seed(cluster.cluster_key())
    real_rotate = key_rotation.rotate

    def rotate_then_lose_the_ack(*a, **k):
        real_rotate(*a, **k)
        raise OperationalError("COMMIT", {}, Exception("connection dropped"))

    monkeypatch.setattr(key_rotation, "rotate", rotate_then_lose_the_ack)
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(new_path)]
    )
    assert result.exit_code == 1
    assert "was committed" in result.output
    assert new_path.exists()


def test_a_database_error_with_no_answer_keeps_the_new_key(keys, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from spark_pulse import cli

    old_path, new_path = keys
    monkeypatch.setattr(
        key_rotation,
        "rotate",
        lambda *a, **k: (_ for _ in ()).throw(
            OperationalError("x", {}, Exception("down"))
        ),
    )
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)
    monkeypatch.setattr(cli, "_rotation_committed", lambda path: None)
    result = CliRunner().invoke(
        main, ["cluster", "key", "rotate", "--new", str(new_path)]
    )
    assert result.exit_code == 1
    assert "Could not tell" in result.output
    assert new_path.exists()


def test_a_seal_with_no_marker_row_is_allowed(keys):
    cluster.forget_rotation_marker()
    assert cluster.seal("config-secrets", b"x", b"aad")


def test_a_seal_is_refused_in_ha_when_the_marker_cannot_be_read(keys, monkeypatch):
    cluster.forget_rotation_marker()
    monkeypatch.setattr(cluster, "_fetch_marker", lambda timeout: cluster._UNREAD)
    monkeypatch.setattr(cluster, "ha_configured", lambda: True)
    with pytest.raises(cluster.ClusterKeyError, match="could not be read"):
        cluster.seal("config-secrets", b"x", b"aad")


def test_an_unreadable_marker_falls_back_to_the_last_one_read(keys, monkeypatch):
    old_path, new_path = keys
    old = cluster.cluster_key()
    new = cluster._read_key(cluster.generate_key_file(new_path))
    key_rotation.rotate(old, new, new_key_file=str(new_path))
    with pytest.raises(cluster.ClusterKeyError, match="rotated"):
        cluster.seal("config-secrets", b"x", b"aad", key=old)  # caches the marker
    monkeypatch.setattr(cluster, "MARKER_CACHE_SECONDS", 0.0)
    monkeypatch.setattr(cluster, "_fetch_marker", lambda timeout: cluster._UNREAD)
    monkeypatch.setattr(cluster, "ha_configured", lambda: True)
    with pytest.raises(cluster.ClusterKeyError, match="rotated"):
        cluster.seal("config-secrets", b"x", b"aad", key=old)
    assert cluster.seal("config-secrets", b"x", b"aad", key=new)


def test_a_damaged_registered_row_is_unreadable_and_a_rotated_one_is_done(keys):
    old = cluster.cluster_key()
    seed(old)
    new_path = keys[1]
    new = cluster._read_key(cluster.generate_key_file(new_path))
    with db.session_scope() as session:
        row = session.execute(text("SELECT name FROM cluster_secrets LIMIT 1")).first()
        session.execute(
            text("UPDATE cluster_secrets SET sealed = 'c1.AAAA.BBBB' WHERE name = :n"),
            {"n": row[0]},
        )
    with pytest.raises(key_rotation.RotationError, match="cluster_secrets: 1"):
        key_rotation.rotate(old, new, new_key_file=str(new_path))
    report = key_rotation.rotate(
        old, new, new_key_file=str(new_path), accept_unreadable=True
    )
    assert report.unreadable_counts == {"cluster_secrets": 1}
    # Rotating again from the old key: everything that opened is already done.
    again = key_rotation.rotate(
        old, new, new_key_file=str(new_path), accept_unreadable=True
    )
    assert again.total == 0 and again.already_rotated


def test_a_wrong_old_key_is_refused_even_when_unreadable_rows_are_accepted(keys):
    seed(cluster.cluster_key())
    wrong = cluster._read_key(cluster.generate_key_file(keys[1]))
    new_path = keys[1].with_name("third.key")
    new = cluster._read_key(cluster.generate_key_file(new_path))
    with pytest.raises(key_rotation.RotationError, match="probably is not the one"):
        key_rotation.rotate(
            wrong, new, new_key_file=str(new_path), accept_unreadable=True
        )
    with db.session_scope() as session:
        assert session.get(db.Meta, cluster.ROTATION_KEY) is None


def test_a_rotation_after_a_read_in_the_same_session_is_not_refused(keys):
    """SQLite refuses ``BEGIN IMMEDIATE`` inside a transaction the session began;
    the lock is taken on a connection of its own."""
    old_path, new_path = keys
    old = cluster.cluster_key()
    seed(old)
    new = cluster._read_key(cluster.generate_key_file(new_path))
    with db.session_scope() as session:
        session.execute(text("SELECT 1 FROM meta")).all()  # a transaction is open
        report = key_rotation.rotate(old, new, new_key_file=str(new_path))
    assert report.total == 5


def test_the_command_exits_3_when_rows_stay_unreadable(keys, monkeypatch):
    old_path, new_path = keys
    old = cluster.cluster_key()
    seed(old)
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)
    secrets = db.Base.metadata.tables["cluster_secrets"]
    with db.session_scope() as session:
        session.execute(secrets.update().values(sealed="damaged, opens under no key"))
    runner = CliRunner()
    refused = runner.invoke(main, ["cluster", "key", "rotate", "--new", str(new_path)])
    assert refused.exit_code == 1, refused.output
    result = runner.invoke(
        main,
        ["cluster", "key", "rotate", "--new", str(new_path), "--accept-unreadable"],
    )
    assert result.exit_code == 3, result.output
    assert "COULD NOT OPEN 1 rows" in result.output
    assert "Rotated." in result.output


def test_a_rotation_refused_after_resealing_writes_nothing(keys):
    """The refusal for an unreadable row comes after rows were re-sealed and
    flushed: the whole transaction must roll back, every value still under the
    old key and no marker written."""
    old_path, new_path = keys
    old = cluster.cluster_key()
    seeded = seed(old)
    with db.session_scope() as session:
        session.execute(
            text("UPDATE cluster_secrets SET sealed = :v"), {"v": "not-a-sealed-value"}
        )
    new_path = cluster.generate_key_file(new_path)
    new = cluster._read_key(new_path)

    with pytest.raises(key_rotation.RotationError, match="could not be opened"):
        key_rotation.rotate(old, new, new_key_file=str(new_path))

    # Every column that did open is still sealed under the old key.
    assert ca_store.DbStore(key=old).load_or_create().private_key_pem() == (
        seeded["ca_key"]
    )
    assert ca_store.DbStore(key=old).issued(seeded["serial"])["node_id"] == "n1"
    with pytest.raises(cluster.SealError):
        ca_store.DbStore(key=new).load_or_create()
    with db.session_scope() as session:
        assert session.get(db.Meta, cluster.ROTATION_KEY) is None
