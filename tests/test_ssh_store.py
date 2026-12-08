"""The SSH identity and known hosts shared across replicas (#310)."""

from __future__ import annotations

import secrets as _secrets

import pytest

from spark_pulse import cluster, db
from spark_pulse.agent import ssh_store
from spark_pulse.agent.bootstrap_transport import generate_keypair


@pytest.fixture
def key():
    return _secrets.token_bytes(32)


@pytest.fixture
def ha(tmp_path, monkeypatch):
    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    assert cluster.ha_mode()


def test_a_key_is_made_once_and_both_replicas_get_it(tmp_path, key):
    one, two = tmp_path / "a", tmp_path / "b"
    private, public = ssh_store.materialise_key(one, key=key)
    again = ssh_store.materialise_key(two, key=key)
    assert again == (private, public)
    for directory in (one, two):
        file = directory / "bootstrap" / "id_ed25519"
        assert file.read_bytes() == private
        assert file.stat().st_mode & 0o777 == 0o600
        assert (
            directory / "bootstrap" / "id_ed25519.pub"
        ).read_text().strip() == public


def test_the_private_half_is_sealed_and_the_wrong_key_refuses(tmp_path, key):
    private, _ = ssh_store.materialise_key(tmp_path / "a", key=key)
    with db.session_scope() as session:
        row = session.get(ssh_store.SshKeyRow, "bootstrap")
        assert private.decode().splitlines()[1] not in row.private_sealed
    with pytest.raises(cluster.SealError):
        ssh_store.materialise_key(tmp_path / "b", key=b"\x02" * 32)


def test_a_replica_with_its_own_key_file_imports_that_one(tmp_path, key):
    pair = generate_keypair("spark-pulse-control-plane")
    bootstrap = tmp_path / "a" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(pair.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(pair.public_openssh + "\n")
    private, public = ssh_store.materialise_key(tmp_path / "a", key=key)
    assert (private, public) == (pair.private_openssh, pair.public_openssh)
    # The other replica now holds the one the nodes trust.
    other = ssh_store.materialise_key(tmp_path / "b", key=key)
    assert other == (pair.private_openssh, pair.public_openssh)


def test_a_different_local_file_is_replaced_by_the_shared_key(tmp_path, key):
    private, _ = ssh_store.materialise_key(tmp_path / "a", key=key)
    stale = tmp_path / "b" / "bootstrap"
    stale.mkdir(parents=True)
    (stale / "id_ed25519").write_bytes(b"not the shared key")
    assert ssh_store.materialise_key(tmp_path / "b", key=key)[0] == private
    assert (stale / "id_ed25519").read_bytes() == private


def test_host_keys_are_rows_rendered_to_a_0600_file(tmp_path):
    assert ssh_store.trust_row("10.0.0.5", "ssh-ed25519 AAAA") is True
    assert ssh_store.trust_row("10.0.0.5", "ssh-ed25519 AAAA") is False
    assert ssh_store.trust_row("[10.0.0.6]:2222", "ssh-rsa BBBB") is True
    path = tmp_path / "ssh" / "known_hosts"
    assert ssh_store.render_known_hosts(path) == 2
    assert path.read_text().splitlines() == [
        "10.0.0.5 ssh-ed25519 AAAA",
        "[10.0.0.6]:2222 ssh-rsa BBBB",
    ]
    assert path.stat().st_mode & 0o777 == 0o600
    # A changed key for the same algorithm replaces the old one.
    assert ssh_store.trust_row("10.0.0.5", "ssh-ed25519 CCCC") is True
    ssh_store.render_known_hosts(path)
    assert "10.0.0.5 ssh-ed25519 CCCC" in path.read_text().splitlines()


def test_trust_host_key_writes_rows_in_ha_mode(ha, tmp_path, monkeypatch):
    from spark_pulse.tools.ssh import trust_host_key  # noqa: F401  (the real one)
    import sys

    ssh = sys.modules["spark_pulse.tools.ssh"]

    monkeypatch.setattr(ssh, "known_hosts_path", lambda: tmp_path / "kh")
    assert ssh.trust_host_key("10.0.0.9", "ssh-ed25519 ZZZZ") is True
    assert ssh.trust_host_key("10.0.0.9", "ssh-ed25519 ZZZZ") is False
    assert ssh_store.known_host_lines() == ["10.0.0.9 ssh-ed25519 ZZZZ"]
    assert (tmp_path / "kh").read_text() == "10.0.0.9 ssh-ed25519 ZZZZ\n"


def test_trust_host_key_stays_a_file_outside_ha(tmp_path, monkeypatch):
    from spark_pulse.tools.ssh import trust_host_key  # noqa: F401  (the real one)
    import sys

    ssh = sys.modules["spark_pulse.tools.ssh"]

    monkeypatch.setattr(ssh, "known_hosts_path", lambda: tmp_path / "kh")
    ssh.trust_host_key("10.0.0.9", "ssh-ed25519 ZZZZ")
    assert (tmp_path / "kh").read_text() == "10.0.0.9 ssh-ed25519 ZZZZ\n"
    assert ssh_store.known_host_lines() == []


def test_the_control_plane_keypair_follows_the_database_in_ha(ha, tmp_path):
    from types import SimpleNamespace

    from spark_pulse.agent.bootstrap import control_plane_keypair

    a = control_plane_keypair(SimpleNamespace(directory=tmp_path / "a"))
    b = control_plane_keypair(SimpleNamespace(directory=tmp_path / "b"))
    assert a.public_openssh == b.public_openssh
    assert a.private_openssh == b.private_openssh


def test_adoption_imports_the_key_and_known_hosts_once(tmp_path, key):
    pair = generate_keypair("spark-pulse-control-plane")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(pair.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(pair.public_openssh + "\n")
    known = tmp_path / "known_hosts"
    known.write_text("# note\n10.0.0.5 ssh-ed25519 AAAA\n")
    assert ssh_store.adopt_files(tmp_path / "agent", known, key=key) is True
    assert ssh_store.adopt_files(tmp_path / "agent", known, key=key) is False
    assert ssh_store.known_host_lines() == ["10.0.0.5 ssh-ed25519 AAAA"]
    assert ssh_store.materialise_key(tmp_path / "other", key=key)[1] == (
        pair.public_openssh
    )


def test_adoption_refuses_a_different_key(tmp_path, key):
    ssh_store.materialise_key(tmp_path / "first", key=key)
    other = generate_keypair("x")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(other.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(other.public_openssh + "\n")
    with pytest.raises(cluster.ClusterKeyError, match="different bootstrap key"):
        ssh_store.adopt_files(tmp_path / "agent", tmp_path / "none", key=key)


def test_switching_an_install_with_known_hosts_into_ha_keeps_them(
    ha, tmp_path, monkeypatch
):
    import sys

    from spark_pulse.tools.ssh import trust_host_key  # noqa: F401  (the real one)

    ssh = sys.modules["spark_pulse.tools.ssh"]
    path = tmp_path / "ssh" / "known_hosts"
    path.parent.mkdir()
    path.write_text("10.0.0.5 ssh-ed25519 OLDKEY\n# comment\n")
    monkeypatch.setattr(ssh, "known_hosts_path", lambda: path)
    # A render with no rows must not wipe the file; it imports it first.
    ssh_store.sync_to_files(tmp_path / "agent", path)
    assert ssh_store.known_host_lines() == ["10.0.0.5 ssh-ed25519 OLDKEY"]
    assert "10.0.0.5 ssh-ed25519 OLDKEY" in path.read_text()
    # A key added afterwards merges rather than replaces.
    ssh.trust_host_key("10.0.0.6", "ssh-ed25519 NEWKEY")
    assert path.read_text().splitlines() == [
        "10.0.0.5 ssh-ed25519 OLDKEY",
        "10.0.0.6 ssh-ed25519 NEWKEY",
    ]


def test_a_file_with_keys_is_never_rendered_over_by_an_empty_table(ha, tmp_path):
    path = tmp_path / "known_hosts"
    path.write_text("10.0.0.5 ssh-ed25519 KEEP\n")
    # The once-only import already ran elsewhere and left no rows: the merge
    # still takes the file's keys, so the render keeps them.
    db.mark_done(ssh_store.HOSTS_IMPORTED_KEY)
    assert ssh_store.render_known_hosts(path) == 1
    assert path.read_text() == "10.0.0.5 ssh-ed25519 KEEP\n"


def test_a_public_file_that_disagrees_with_the_private_key_is_refused(tmp_path, key):
    pair = generate_keypair("a")
    other = generate_keypair("b")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(pair.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(other.public_openssh + "\n")
    with pytest.raises(ssh_store.KeyMismatch):
        ssh_store.materialise_key(tmp_path / "agent", key=key)
    with db.session_scope() as session:
        assert session.get(ssh_store.SshKeyRow, "bootstrap") is None


def test_a_private_key_that_does_not_parse_is_not_sealed(tmp_path, key):
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(b"garbage")
    with pytest.raises(ssh_store.KeyMismatch, match="does not parse"):
        ssh_store.materialise_key(tmp_path / "agent", key=key)


def test_the_public_half_is_derived_from_the_private_key(tmp_path, key):
    pair = generate_keypair("x")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(pair.private_openssh)
    _, public = ssh_store.materialise_key(tmp_path / "agent", key=key)
    assert public.split()[:2] == pair.public_openssh.split()[:2]


def test_a_standbys_extra_keys_survive_a_lease_gain(ha, tmp_path):
    a = tmp_path / "a-known"
    b = tmp_path / "b-known"
    ssh_store.trust_row("10.0.0.5", "ssh-ed25519 FROMA")
    ssh_store.sync_to_files(tmp_path / "ag-a", a)
    ssh_store.sync_to_files(tmp_path / "ag-b", b)
    # Replica B confirmed another node while it led, then lost the lease and
    # was out of step with the rows.
    b.write_text(b.read_text() + "10.0.0.7 ssh-ed25519 ONLYB\n")
    ssh_store.sync_to_files(tmp_path / "ag-b", b)
    assert "10.0.0.7 ssh-ed25519 ONLYB" in b.read_text().splitlines()
    ssh_store.sync_to_files(tmp_path / "ag-a", a)
    assert "10.0.0.7 ssh-ed25519 ONLYB" in a.read_text().splitlines()


def test_adoption_with_nothing_to_import_sets_no_marker(tmp_path, key):
    assert (
        ssh_store.adopt_files(tmp_path / "agent", tmp_path / "none", key=key) is False
    )
    assert not db.is_done(ssh_store.ADOPTED_KEY)


def test_adoption_checks_the_database_key_before_anything_moves(tmp_path, key):
    ssh_store.materialise_key(tmp_path / "first", key=key)
    other = generate_keypair("x")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(other.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(other.public_openssh + "\n")
    with pytest.raises(cluster.ClusterKeyError, match="different bootstrap key"):
        ssh_store.check_adoptable(tmp_path / "agent", tmp_path / "none")


def test_a_row_another_replica_inserted_is_a_duplicate(tmp_path, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    real = ssh_store._trust_row_once
    calls = []

    def racing(pattern, entry):
        if not calls:
            calls.append(1)
            real(pattern, entry)  # the other replica wins
            raise IntegrityError("x", {}, Exception("dup"))
        return real(pattern, entry)

    monkeypatch.setattr(ssh_store, "_trust_row_once", racing)
    assert ssh_store.trust_row("10.0.0.9", "ssh-ed25519 AAAA") is False
    assert ssh_store.known_host_lines() == ["10.0.0.9 ssh-ed25519 AAAA"]


def test_the_private_half_is_unsealed_once_per_row(tmp_path, key, monkeypatch):
    ssh_store.materialise_key(tmp_path / "a", key=key)
    calls = []
    real = cluster.unseal
    monkeypatch.setattr(
        cluster, "unseal", lambda *a, **k: calls.append(1) or real(*a, **k)
    )
    ssh_store._cache.clear()
    ssh_store.materialise_key(tmp_path / "a", key=key)
    ssh_store.materialise_key(tmp_path / "b", key=key)
    assert len(calls) == 1


def test_a_stale_pub_file_is_rewritten(tmp_path, key):
    _, public = ssh_store.materialise_key(tmp_path / "a", key=key)
    pub = tmp_path / "a" / "bootstrap" / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 WRONG\n")
    ssh_store.materialise_key(tmp_path / "a", key=key)
    assert pub.read_text().strip() == public


def test_a_different_local_key_is_kept_not_overwritten(tmp_path, key, caplog):
    other = generate_keypair("local")
    bootstrap = tmp_path / "bootstrap"
    bootstrap.mkdir()
    (bootstrap / "id_ed25519").write_bytes(other.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(other.public_openssh + "\n")
    # The database already holds another key.
    shared = generate_keypair("shared")
    ssh_store._store_key(shared.private_openssh, shared.public_openssh, key)
    _, public = ssh_store.materialise_key(tmp_path, key=key)
    assert public == shared.public_openssh
    kept = [p for p in bootstrap.glob("id_ed25519.local-*") if p.suffix != ".pub"]
    assert len(kept) == 1
    assert kept[0].read_bytes() == other.private_openssh
    assert kept[0].stat().st_mode & 0o777 == 0o600
    kept_pub = (kept[0].parent / f"{kept[0].name}.pub").read_text().split()
    assert kept_pub[:2] == other.public_openssh.split()[:2]
    assert ssh_store.fingerprint(other.public_openssh) in caplog.text
    assert ssh_store.fingerprint(shared.public_openssh) in caplog.text


def _racing(real, once):
    """``real``, but the first call raises as if another replica inserted first."""
    from sqlalchemy.exc import IntegrityError

    calls = []

    def wrapper(*args, **kwargs):
        if not calls:
            calls.append(1)
            once()
            raise IntegrityError("x", {}, Exception("dup"))
        return real(*args, **kwargs)

    return wrapper


def test_trust_row_retries_and_replaces_a_different_key(monkeypatch):
    real = ssh_store._trust_row_once
    monkeypatch.setattr(
        ssh_store,
        "_trust_row_once",
        _racing(real, lambda: real("10.0.0.9", "ssh-ed25519 OLD")),
    )
    assert ssh_store.trust_row("10.0.0.9", "ssh-ed25519 NEW") is True
    assert ssh_store.known_host_lines() == ["10.0.0.9 ssh-ed25519 NEW"]


def test_import_known_hosts_survives_a_concurrent_insert(tmp_path, monkeypatch):
    path = tmp_path / "known_hosts"
    path.write_text("10.0.0.5 ssh-ed25519 AAAA\n")
    real = ssh_store._add_missing
    monkeypatch.setattr(
        ssh_store,
        "_add_missing",
        _racing(
            real, lambda: ssh_store._trust_row_once("10.0.0.5", "ssh-ed25519 AAAA")
        ),
    )
    assert ssh_store.import_known_hosts(path) in (0, 1)
    assert ssh_store.known_host_lines() == ["10.0.0.5 ssh-ed25519 AAAA"]


def test_adopt_files_survives_a_concurrent_key_insert(tmp_path, key, monkeypatch):
    pair = generate_keypair("local")
    bootstrap = tmp_path / "agent" / "bootstrap"
    bootstrap.mkdir(parents=True)
    (bootstrap / "id_ed25519").write_bytes(pair.private_openssh)
    (bootstrap / "id_ed25519.pub").write_text(pair.public_openssh + "\n")
    real = ssh_store._add_missing
    monkeypatch.setattr(
        ssh_store,
        "_add_missing",
        _racing(real, lambda: None),
    )
    known = tmp_path / "known_hosts"
    known.write_text("10.0.0.5 ssh-ed25519 AAAA\n")
    assert ssh_store.adopt_files(tmp_path / "agent", known, key=key) in (True, False)
    got = ssh_store.materialise_key(tmp_path / "x", key=key)[1]
    assert got.split()[:2] == pair.public_openssh.split()[:2]
