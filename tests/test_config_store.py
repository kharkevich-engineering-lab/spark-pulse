"""Settings and secrets behind one store: files by default, rows in HA mode (#292)."""

from __future__ import annotations

import json
import secrets as _secrets

import pytest
from sqlalchemy import select

from spark_pulse import cluster, config as config_module, config_store, db


@pytest.fixture
def files(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(config_module, "_SECRETS_PATH", tmp_path / "secrets.json")
    return tmp_path


@pytest.fixture
def key():
    return _secrets.token_bytes(32)


@pytest.fixture(params=["files", "database"])
def any_store(request, files, key):
    if request.param == "files":
        return config_store.FileConfigStore()
    return config_store.DbConfigStore(key=key)


# -- one contract, both implementations --------------------------------------


def test_settings_round_trip_and_modify(any_store):
    assert any_store.load_settings() == {}
    any_store.modify_settings(lambda data: data.update(webui_port=9100))
    any_store.modify_settings(lambda data: data.update(theme="dark"))
    assert any_store.load_settings() == {"webui_port": 9100, "theme": "dark"}


def test_secrets_round_trip_and_delete(any_store):
    any_store.modify_secrets(lambda data: data.update(hf_token="hf_abc"))
    assert any_store.load_secrets() == {"hf_token": "hf_abc"}
    any_store.modify_secrets(lambda data: data.pop("hf_token"))
    assert any_store.load_secrets() == {}


# -- the files, untouched ------------------------------------------------------


def test_the_file_store_writes_the_same_bytes_and_creates_no_rows(files):
    store = config_store.FileConfigStore()
    store.modify_settings(lambda data: data.update(webui_port=9100))
    store.modify_secrets(lambda data: data.update(hf_token="t"))
    assert json.loads((files / "settings.json").read_text()) == {"webui_port": 9100}
    assert (files / "secrets.json").read_text() == '{"hf_token": "t"}'
    assert (files / "secrets.json").stat().st_mode & 0o777 == 0o600
    assert (files / "settings.json").stat().st_mode & 0o777 == 0o600
    with db.session_scope() as session:
        assert session.execute(select(config_store.ConfigRow)).first() is None
        assert session.execute(select(config_store.SecretRow)).first() is None


def test_store_is_the_files_outside_ha_mode():
    assert isinstance(config_store.store(), config_store.FileConfigStore)


# -- the database --------------------------------------------------------------


def test_the_first_ha_start_imports_the_files_once_and_scrubs_them(files, key):
    (files / "settings.json").write_text(
        json.dumps(
            {
                "webui_port": 9100,
                "oidc_client_secret": "s3",
                "model_sources": [{"name": "hub", "token": "hf_src"}],
            }
        )
    )
    (files / "secrets.json").write_text(json.dumps({"hf_token": "hf_abc"}))
    store = config_store.DbConfigStore(key=key)
    loaded = store.load_settings()
    assert loaded["oidc_client_secret"] == "s3"
    assert loaded["model_sources"] == [{"name": "hub", "token": "hf_src"}]
    assert store.load_secrets() == {"hf_token": "hf_abc"}
    # The clear row holds none of them.
    with db.session_scope() as session:
        body = session.get(config_store.ConfigRow, "settings").body
    assert "s3" not in body and "hf_src" not in body and "hf_abc" not in body
    # The files lost them, at 0600, with a note.
    assert "oidc_client_secret" not in json.loads((files / "settings.json").read_text())
    assert "hf_src" not in (files / "settings.json").read_text()
    assert "hf_abc" not in (files / "secrets.json").read_text()
    assert "cluster store" in (files / "secrets.json").read_text()
    assert (files / "secrets.json").stat().st_mode & 0o777 == 0o600
    assert (files / "settings.json").stat().st_mode & 0o777 == 0o600
    # Never again: a file edited afterwards is not re-imported.
    (files / "settings.json").write_text(json.dumps({"webui_port": 1}))
    assert store.import_files() is False
    assert store.load_settings()["webui_port"] == 9100
    assert db.is_done(config_store.IMPORTED_KEY)


def test_database_url_stays_per_replica_and_out_of_the_cluster_store(files, key):
    (files / "settings.json").write_text(
        json.dumps({"database_url": "postgresql://u:pw123@h/db", "webui_port": 9})
    )
    store = config_store.DbConfigStore(key=key)
    assert "database_url" not in store.load_settings()
    store.modify_settings(lambda d: d.update(database_url="postgresql://x:pw999@h/db"))
    with db.session_scope() as session:
        assert "pw" not in session.get(config_store.ConfigRow, "settings").body
        row = session.get(config_store.SecretRow, "secrets")
        opened = store._open(row.sealed, row.version)
    assert "database_url" not in json.dumps(opened)
    assert "database_url" not in store.load_settings()
    # The replica's own file keeps it, scrub or not.
    assert "pw123" in (files / "settings.json").read_text()


def test_an_unreadable_file_aborts_the_import_without_the_marker(files, key):
    (files / "settings.json").write_text("{not json")
    store = config_store.DbConfigStore(key=key)
    with pytest.raises(config_store.ConfigImportError, match="not valid JSON"):
        store.load_settings()
    assert not db.is_done(config_store.IMPORTED_KEY)
    (files / "settings.json").write_text("[1]")
    with pytest.raises(config_store.ConfigImportError, match="not a JSON object"):
        store.import_files()
    (files / "settings.json").write_text(json.dumps({"webui_port": 5}))
    assert store.import_files() is True


def test_adopting_another_replicas_files_is_explicit(files, key, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "s.json").write_text(json.dumps({"webui_port": 7}))
    (other / "k.json").write_text(json.dumps({"hf_token": "hf_other"}))
    store = config_store.DbConfigStore(key=key)
    assert store.import_files(other / "s.json", other / "k.json") is True
    assert store.load_secrets() == {"hf_token": "hf_other"}
    # Another replica's files are left as they are.
    assert "hf_other" in (other / "k.json").read_text()
    assert store.import_files(other / "s.json", other / "k.json") is False
    (other / "k.json").write_text(json.dumps({"hf_token": "hf_newer"}))
    assert store.import_files(other / "s.json", other / "k.json", force=True)
    assert store.load_secrets() == {"hf_token": "hf_newer"}


def test_a_secret_is_sealed_and_a_dump_without_the_key_recovers_nothing(files, key):
    store = config_store.DbConfigStore(key=key)
    store.modify_secrets(lambda data: data.update(hf_token="hf_plaintext_value"))
    with db.session_scope() as session:
        sealed = session.get(config_store.SecretRow, "secrets").sealed
        body = session.get(config_store.ConfigRow, "settings").body
    assert "hf_plaintext_value" not in sealed
    assert "hf_plaintext_value" not in body
    other = config_store.DbConfigStore(key=b"\x01" * 32)
    with pytest.raises(cluster.SealError):
        other.load_secrets()


def test_a_sealed_row_is_bound_to_its_version(files, key):
    store = config_store.DbConfigStore(key=key)
    store.modify_secrets(lambda data: data.update(hf_token="t"))
    with db.session_scope() as session:
        session.get(config_store.SecretRow, "secrets").version += 5
    with pytest.raises(cluster.SealError):
        config_store.DbConfigStore(key=key).load_secrets()


def test_a_transient_database_error_serves_the_last_good_value(files, key, monkeypatch):
    monkeypatch.setattr(config_store, "REFRESH_SECONDS", 0.0)
    store = config_store.DbConfigStore(key=key)
    store.modify_secrets(lambda data: data.update(hf_token="good"))
    assert store.load_secrets() == {"hf_token": "good"}

    def broken():
        raise RuntimeError("connection reset")

    monkeypatch.setattr(db, "session_scope", broken)
    assert store.load_secrets() == {"hf_token": "good"}


def test_cluster_rows_without_a_key_refuse_to_fall_back_to_the_files(
    files, key, monkeypatch
):
    config_store.DbConfigStore(key=key).modify_secrets(lambda d: d.update(a="b"))
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    monkeypatch.setattr(config_store, "_orphan_checked", False)
    with pytest.raises(cluster.ClusterKeyMissing, match="sealed with the cluster key"):
        config_store.check_ready()
    # The config read path never runs the check.
    assert config_store.store() is config_store.FILES


def test_a_database_error_in_the_orphan_check_reads_as_not_orphaned(
    files, monkeypatch, caplog
):
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    monkeypatch.setattr(config_store, "_orphan_checked", False)

    def down(_key):
        raise RuntimeError("database down")

    monkeypatch.setattr(db, "is_done", down)
    config_store.check_not_orphaned()
    assert "could not check" in caplog.text


def test_a_version_moves_on_every_settings_write(files, key):
    store = config_store.DbConfigStore(key=key)
    before = store.version()
    store.modify_settings(lambda data: data.update(a=1))
    assert store.version() != before


def test_a_stale_writer_re_applies_its_change(files, key):
    """Two replicas writing at once: neither update is lost."""
    store = config_store.DbConfigStore(key=key)
    store.load_settings()
    interleaved = []

    def change(data):
        if not interleaved:
            interleaved.append(1)
            # Another replica commits between our read and our write.
            config_store.DbConfigStore(key=key).modify_settings(
                lambda other: other.update(from_b=2)
            )
        data["from_a"] = 1

    store.modify_settings(change)
    assert store.load_settings() == {"from_a": 1, "from_b": 2}


# -- config over the store -----------------------------------------------------


@pytest.fixture
def ha(files, tmp_path, monkeypatch):
    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    monkeypatch.setattr(config_store, "REFRESH_SECONDS", 0.0)
    assert cluster.ha_mode()


def test_a_change_through_one_replica_is_read_by_the_other(ha):
    one, two = config_module._Config(), config_module._Config()
    assert two.thread_pool_size == one.thread_pool_size
    one.update(thread_pool_size=77)
    one.save_secret("hf_token", "hf_shared")
    assert two.thread_pool_size == 77
    assert two.hf_token == "hf_shared"
    assert one.hf_token_masked().endswith("ared")
    two.delete_secret("hf_token")
    assert one.hf_token == ""


def test_saving_a_secret_in_ha_removes_it_from_the_local_file(ha, files):
    (files / "secrets.json").write_text(json.dumps({"hf_token": "old", "x": "y"}))
    config_module._Config().save_secret("hf_token", "new")
    assert "hf_token" not in (files / "secrets.json").read_text()


def test_an_environment_override_wins_and_is_per_replica(ha, monkeypatch):
    monkeypatch.setenv("WEBUI_PORT", "8777")
    one = config_module._Config()
    one.update(webui_port=9999)  # refused: the environment owns it
    assert one.webui_port == 8777
    assert one.env_managed == ["webui_port"]
    monkeypatch.delenv("WEBUI_PORT")
    other = config_module._Config()
    assert other.env_managed == []  # process configuration, not shared state


def test_a_secret_setting_is_sealed_not_written_to_the_clear_row(ha):
    cfg = config_module._Config()
    cfg.update(oidc_client_secret="shh", theme="dark")
    with db.session_scope() as session:
        assert "shh" not in session.get(config_store.ConfigRow, "settings").body
    assert config_store.store().load_settings()["oidc_client_secret"] == "shh"


def test_a_wrong_key_refuses_to_serve_stale_settings(ha, files, tmp_path, monkeypatch):
    cfg = config_module._Config()
    cfg.update(thread_pool_size=33)
    assert cfg.thread_pool_size == 33
    right = cluster.key_file()
    other = cluster.generate_key_file(tmp_path / "other.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(other))
    try:
        with pytest.raises(cluster.ClusterKeyError):
            cfg._refresh()
    finally:
        monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(right))


def test_a_transient_error_keeps_the_loaded_settings(ha, files, monkeypatch):
    cfg = config_module._Config()
    cfg.update(thread_pool_size=34)
    assert cfg.thread_pool_size == 34

    def broken():
        raise RuntimeError("connection reset")

    monkeypatch.setattr(db, "session_scope", broken)
    cfg._refresh()
    assert cfg.thread_pool_size == 34


def test_database_url_updates_go_to_this_replicas_file(ha, files):
    cfg = config_module._Config()
    cfg.update(database_url="postgresql://u@h/db")
    assert json.loads((files / "settings.json").read_text())["database_url"]
    assert cfg._data["database_url"] == "postgresql://u@h/db"
    assert "database_url" not in config_store.store().load_settings()


# -- the third review ------------------------------------------------------------


def test_a_forced_import_merges_secrets_and_refuses_a_scrubbed_file(
    files, key, tmp_path
):
    other = tmp_path / "other"
    other.mkdir()
    (other / "s.json").write_text(json.dumps({"webui_port": 7}))
    (other / "k.json").write_text(json.dumps({"hf_token": "hf_a", "keep": "me"}))
    store = config_store.DbConfigStore(key=key)
    assert store.import_files(other / "s.json", other / "k.json")
    (other / "k.json").write_text(json.dumps({"_note": config_store.NOTE}))
    with pytest.raises(config_store.ConfigImportError, match="scrub note"):
        store.import_files(other / "s.json", other / "k.json", force=True)
    (other / "k.json").write_text(json.dumps({"hf_token": "hf_b"}))
    assert store.import_files(other / "s.json", other / "k.json", force=True)
    assert store.load_secrets() == {"hf_token": "hf_b", "keep": "me"}


def test_adopt_settings_force_needs_both_files(files):
    from click.testing import CliRunner

    from spark_pulse.cli import main

    result = CliRunner().invoke(
        main, ["cluster", "adopt-settings", "--force", "--settings", "x.json"]
    )
    assert result.exit_code != 0


def test_the_version_and_settings_come_from_one_snapshot(ha):
    store = config_store.store()
    store.modify_settings(lambda d: d.update(thread_pool_size=3))
    version, settings = store.load_versioned()
    assert version == store.version()
    assert settings["thread_pool_size"] == 3


def test_a_write_installs_the_new_snapshot(ha):
    store = config_store.store()
    store.modify_settings(lambda d: d.update(thread_pool_size=4))
    assert store._snap is not None
    assert store._snap[1]["thread_pool_size"] == 4


def test_a_fatal_error_met_off_the_loop_is_raised_on_the_next_read(ha, monkeypatch):
    store = config_store.store()
    store.load_settings()
    real_snap = store._snap

    def boom():
        raise cluster.ClusterKeyError("wrong key")

    with monkeypatch.context() as patched:
        patched.setattr(store, "_read", boom)
        store._snap = (0, {}, {})
        store._refresh_quietly()
        assert store._error is not None
        with pytest.raises(cluster.ClusterKeyError):
            store.load_settings()
    store._error, store._snap, store._checked = None, real_snap, 0.0


def test_a_fatal_refresh_failure_throttles_the_next_refresh(ha, monkeypatch):
    monkeypatch.setattr(config_store, "REFRESH_SECONDS", 60.0)
    store = config_store.store()
    store.load_settings()

    def boom():
        raise cluster.ClusterKeyError("wrong key")

    monkeypatch.setattr(store, "_read", boom)
    monkeypatch.setattr(store, "_snap", (0, {}, {}))
    store._checked = 0.0
    with pytest.raises(cluster.ClusterKeyError):
        store._refresh()
    assert store._checked > 0.0


def test_a_replica_scrubs_only_what_the_database_holds_unchanged(ha, files, caplog):
    config_store.store().modify_secrets(lambda d: d.update(hf_token="shared", a="1"))
    # Replica B: the same "a", but its own different token.
    (files / "secrets.json").write_text(json.dumps({"hf_token": "mine", "a": "1"}))
    config_store.DbConfigStore(key=cluster.cluster_key())._ensure()
    left = json.loads((files / "secrets.json").read_text())
    assert left["hf_token"] == "mine"
    assert "a" not in left
    assert "hf_token" in caplog.text and "adopt-settings" in caplog.text


def test_import_files_does_not_read_the_files_once_the_marker_is_set(files, key):
    store = config_store.DbConfigStore(key=key)
    assert store.import_files() is True
    (files / "settings.json").write_text("{not json")
    assert store.import_files() is False


def test_deleting_an_absent_secret_does_not_bump_the_version(ha):
    store = config_store.store()
    store.modify_secrets(lambda d: d.update(x="y"))
    before = store.version()
    store.modify_secrets(lambda d: d.pop("absent", None))
    assert store.version() == before
    store.modify_secrets(lambda d: d.pop("x", None))
    assert store.version() == before + 1


def test_patching_config_data_still_works(files):
    from unittest.mock import patch

    original = config_module.config._data
    with patch.object(config_module.config, "_data", {"thread_pool_size": 0}):
        assert config_module.config._data == {"thread_pool_size": 0}
    assert config_module.config._data == original


def test_a_database_outage_after_the_first_load_keeps_serving_settings(
    ha, files, monkeypatch
):
    cfg = config_module._Config()
    cfg.update(thread_pool_size=35)
    assert cfg.thread_pool_size == 35

    def down():
        raise RuntimeError("database down")

    # The engine behind store() is unreachable, not just one read.
    monkeypatch.setattr(db, "engine", down)
    cfg._refresh()
    assert cfg.thread_pool_size == 35


def test_a_vanished_key_file_keeps_the_loaded_settings_and_logs_once(ha, files, caplog):
    cfg = config_module._Config()
    cfg.update(thread_pool_size=36)
    cluster.key_file().unlink()
    for _ in range(3):
        cfg._refresh()
    assert cfg.thread_pool_size == 36
    assert caplog.text.count("the cluster key is unusable") == 1


# -- two writers of one file never lose each other's keys ---------------------


@pytest.mark.parametrize("which", ["settings", "secrets"])
def test_overlapping_writers_keep_each_others_keys(files, monkeypatch, which):
    """The interleaving is forced, not timed.

    Writer A is inside its change when writer B starts. Without a lock B loads
    the file before A has saved, and whichever saves last drops the other's key.
    A waits until B has *tried* to load (an event, bounded only so a held lock
    cannot hang the test); with the lock B cannot, A simply finishes first.
    """
    import threading

    store = config_store.FileConfigStore()
    loader = "_load_user_settings" if which == "settings" else "_load_secrets"
    modify = store.modify_settings if which == "settings" else store.modify_secrets
    real_load = getattr(config_module, loader)
    b_tried = threading.Event()
    a_inside = threading.Event()

    def watched_load():
        if threading.current_thread().name == "writer-b":
            b_tried.set()
        return real_load()

    monkeypatch.setattr(config_module, loader, watched_load)

    def a_change(data):
        a_inside.set()
        b_tried.wait(timeout=0.5)  # without the lock this returns at once
        data["a"] = 1

    def run_a():
        modify(a_change)

    def run_b():
        a_inside.wait()
        modify(lambda data: data.update(b=2))

    threads = [
        threading.Thread(target=run_a, name="writer-a"),
        threading.Thread(target=run_b, name="writer-b"),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert real_load() == {"a": 1, "b": 2}


def test_the_file_lock_is_held_against_another_process(tmp_path):
    """An flock on a sibling file, so the CLI (another process) waits too."""
    import fcntl
    import os

    from spark_pulse.tools.atomic_json import file_lock

    target = tmp_path / "settings.json"
    with file_lock(target):
        fd = os.open(tmp_path / "settings.json.lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
    fd = os.open(tmp_path / "settings.json.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free again
    finally:
        os.close(fd)


def test_the_file_lock_is_reentrant_for_the_thread_that_holds_it(tmp_path):
    from spark_pulse.tools.atomic_json import file_lock

    with file_lock(tmp_path / "x.json"), file_lock(tmp_path / "x.json"):
        pass
