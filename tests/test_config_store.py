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


def test_the_first_ha_start_imports_the_files_once(files, key):
    (files / "settings.json").write_text(
        json.dumps({"webui_port": 9100, "oidc_client_secret": "s3"})
    )
    (files / "secrets.json").write_text(json.dumps({"hf_token": "hf_abc"}))
    store = config_store.DbConfigStore(key=key)
    assert store.load_settings() == {"webui_port": 9100}  # the secret left it
    assert store.load_secrets() == {"hf_token": "hf_abc", "oidc_client_secret": "s3"}
    # Never again: a file edited afterwards is not re-imported.
    (files / "settings.json").write_text(json.dumps({"webui_port": 1}))
    assert store.import_files() is False
    assert store.load_settings() == {"webui_port": 9100}
    assert db.is_done(config_store.IMPORTED_KEY)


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
    monkeypatch.setattr(config_module, "_REFRESH_SECONDS", 0.0)
    assert cluster.ha_mode()


def test_a_change_through_one_replica_is_read_by_the_other(ha):
    one, two = config_module._Config(), config_module._Config()
    assert two.thread_pool_size == one.thread_pool_size
    one.update(thread_pool_size=77)
    one.save_secret("hf_token", "hf_shared")
    assert two.thread_pool_size == 77
    assert two.hf_token == "hf_shared"
    assert one.hf_token_masked().endswith("ared")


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
    assert config_store.store().load_secrets()["oidc_client_secret"] == "shh"
