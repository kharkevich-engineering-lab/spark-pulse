"""Two control planes on one PostgreSQL share state, not files (#292, #310, #316)."""

from __future__ import annotations

import pytest
from sqlalchemy import update

from spark_pulse import cluster, config as config_module, config_store, db, mcp_confirm
from spark_pulse.agent import ssh_store
from spark_pulse.mcp_tools import TOOLS_BY_NAME
from spark_pulse.tools.leadership import ControlLease, Leadership


def lease(holder: str) -> Leadership:
    return Leadership(
        holder=holder, url="https://x.example", ha=True, background_gain=False
    )


def expire() -> None:
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(expires_at=0.0))


@pytest.fixture
def fast_refresh(monkeypatch):
    monkeypatch.setattr(config_store, "REFRESH_SECONDS", 0.0)


def test_a_setting_and_a_token_changed_on_one_replica_are_read_on_the_other(
    ha_env, fast_refresh
):
    a, b = lease("a:1:aa"), lease("b:2:bb")
    one, two = config_module._Config(), config_module._Config()
    a.tick()
    one.update(thread_pool_size=61)
    one.save_secret("hf_token", "hf_from_one")
    assert two.thread_pool_size == 61
    assert two.hf_token == "hf_from_one"
    # After a leader change the new leader writes and the old one reads it.
    expire()
    b.tick()
    assert b.is_leader()
    two.update(thread_pool_size=62)
    two.save_secret("hf_token", "hf_from_two")
    assert one.thread_pool_size == 62
    assert one.hf_token == "hf_from_two"


def test_the_token_is_sealed_in_postgres_and_the_wrong_key_refuses(ha_env):
    config_module._Config().save_secret("hf_token", "hf_never_in_clear")
    with db.session_scope() as session:
        sealed = session.get(config_store.SecretRow, "secrets").sealed
    assert "hf_never_in_clear" not in sealed
    with pytest.raises(cluster.SealError):
        config_store.DbConfigStore(key=b"\x03" * 32).load_secrets()


def test_the_new_leader_has_the_old_leaders_ssh_identity_and_host_keys(
    ha_env, tmp_path
):
    from types import SimpleNamespace

    from spark_pulse.agent.bootstrap import control_plane_keypair

    first_dir, second_dir = tmp_path / "a-agent", tmp_path / "b-agent"
    old = control_plane_keypair(SimpleNamespace(directory=first_dir))
    ssh_store.trust_row("10.1.1.1", "ssh-ed25519 NODEKEY")
    ssh_store.sync_to_files(first_dir, tmp_path / "a-known")

    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    expire()
    b.tick()
    assert b.is_leader()
    ssh_store.sync_to_files(second_dir, tmp_path / "b-known")
    new = control_plane_keypair(SimpleNamespace(directory=second_dir))
    assert new.private_openssh == old.private_openssh
    assert (second_dir / "bootstrap" / "id_ed25519").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "b-known").read_text() == "10.1.1.1 ssh-ed25519 NODEKEY\n"


def test_a_confirmation_is_spent_once_across_two_replicas(ha_env, monkeypatch):
    tool = TOOLS_BY_NAME["delete_benchmark"]
    args = {"id": "b-1"}
    state = mcp_confirm.ask(tool, args, subject="alice")["requestState"]
    # Replica B is another process: its own random key would not verify this.
    monkeypatch.setattr(mcp_confirm, "_KEY", b"\x07" * 32)
    payload = mcp_confirm.read_state(state, tool=tool, args=args, subject="alice")
    mcp_confirm.consume(payload)
    with pytest.raises(mcp_confirm.StateError, match="already used"):
        mcp_confirm.consume(payload)
    with pytest.raises(mcp_confirm.StateError, match="already used"):
        mcp_confirm.read_state(state, tool=tool, args=args, subject="alice")


def test_a_custom_recipe_and_a_multi_file_mod_follow_a_leader_change(
    ha_env, tmp_path, monkeypatch
):
    from spark_pulse import library_store
    from spark_pulse.tools import custom_files

    def use(name: str):
        root = tmp_path / name
        monkeypatch.setattr(custom_files, "_CUSTOM_RECIPES_DIR", root / "recipes")
        monkeypatch.setattr(custom_files, "_CUSTOM_MODS_DIR", root / "mods")

    use("a")
    custom_files.upload_custom_recipe(b"name: Up\n", "up.yaml")
    custom_files.save_custom_mod("custom/m", {"run.sh": "echo", "sub/x.patch": "d"})
    custom_files.save_custom_recipe("custom/gone", "name: G\n")
    use("b")
    library_store.sync_to_files()
    assert custom_files.get_custom_mod_files("custom/m")["files"] == {
        "run.sh": "echo",
        "sub/x.patch": "d",
    }
    use("a")
    custom_files.delete_custom_recipe("custom/gone")
    use("b")
    library_store.sync_to_files()
    ids = {r["id"] for r in custom_files.discover_custom_recipes()}
    assert ids == {"custom/up"}
