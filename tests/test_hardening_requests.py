"""Which requests and sign-ins this control plane accepts.

Host names while sign-in is off, the strict reading of ``auth_enabled``, the
sign-in allowlist, hashed session ids, the refresh family's lifetime, file
permissions of the config directory, and credential redaction.
"""

from __future__ import annotations

import os
import socket
import stat
import time
from urllib.parse import parse_qs, urlparse

import httpx
import oidc_provider_mock
import pytest
from fastapi.testclient import TestClient

from spark_pulse import config as config_module
from spark_pulse import oauth_store, sessions, signin_policy
from spark_pulse.app import create_app
from spark_pulse.config import AuthConfigError, assert_auth_config_complete, config


@pytest.fixture(autouse=True)
def private_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(config_module, "_SECRETS_PATH", tmp_path / "secrets.json")
    monkeypatch.delenv("SPARK_PULSE_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("SPARK_PULSE_ALLOWED_HOSTS", raising=False)
    # The guard stands down in simulation; these tests are about it.
    monkeypatch.setenv("SIMULATION_MODE", "0")
    snapshot = dict(config._data)
    yield
    config._data.clear()
    config._data.update(snapshot)


def _client(host: str) -> TestClient:
    return TestClient(create_app(), base_url=f"http://{host}")


# ── Host names while sign-in is off ─────────────────────────────────────────


def test_an_unknown_host_is_refused_and_the_answer_says_how_to_allow_it():
    with _client("evil.example") as client:
        response = client.get("/api/recipes")
    assert response.status_code == 421
    assert "allowed_hosts" in response.json()["detail"]


@pytest.mark.parametrize(
    "host", ["192.168.1.20:8100", "127.0.0.1:8100", "localhost:8100"]
)
def test_ip_literals_and_localhost_keep_working(host):
    with _client(host) as client:
        assert client.get("/api/recipes").status_code == 200


def test_an_ipv6_literal_host_is_read_without_its_brackets_and_port():
    from spark_pulse import host_guard

    assert host_guard.split_host("[::1]:8100") == "::1"
    assert host_guard.host_is_allowed("[fd00::5]:8100") is True


def test_a_lan_install_on_all_interfaces_with_sign_in_off_needs_no_new_setting(
    monkeypatch,
):
    """A bare ``uvicorn --host 0.0.0.0`` unit (no SPARK_PULSE_BIND_HOST) with
    auth off, reached by the LAN address: a browser, curl and an MCP client
    all keep working, and the app still starts."""
    monkeypatch.delenv("SPARK_PULSE_BIND_HOST", raising=False)
    monkeypatch.delenv("SPARK_PULSE_ALLOW_INSECURE_BIND", raising=False)
    lan = "192.168.1.20:8100"
    with _client(lan) as client:
        assert client.get("/api/recipes").status_code == 200  # curl: no Origin
        browser = client.put(
            "/api/settings",
            json={"job_retention_days": 1},
            headers={"Origin": f"http://{lan}"},
        )
        assert browser.status_code != 421 and browser.status_code != 403
        mcp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert mcp.status_code != 421


def test_this_machines_own_names_work():
    short = socket.gethostname().split(".", 1)[0]
    for host in (short, f"{short}.local"):
        with _client(host) as client:
            assert client.get("/api/recipes").status_code == 200


def test_the_mcp_bridges_internal_host_is_accepted():
    with _client("spark-pulse.internal") as client:
        assert client.get("/api/recipes").status_code == 200


def test_the_guard_stands_down_in_simulation(monkeypatch):
    monkeypatch.setenv("SIMULATION_MODE", "1")
    with _client("anything.example") as client:
        assert client.get("/api/recipes").status_code == 200


def test_the_probe_and_the_agent_download_need_no_known_host():
    with _client("evil.example") as client:
        assert client.get("/health").status_code == 200
        assert client.get("/agent/bin").status_code != 421


def test_allowed_hosts_setting_external_url_and_env(monkeypatch):
    monkeypatch.setitem(config._data, "allowed_hosts", ["spark.corp.example"])
    with _client("spark.corp.example") as client:
        assert client.get("/api/recipes").status_code == 200
    monkeypatch.setitem(config._data, "external_url", "https://pulse.example:8443")
    with _client("pulse.example:8443") as client:
        assert client.get("/api/recipes").status_code == 200
    monkeypatch.setenv("SPARK_PULSE_ALLOWED_HOSTS", "a.example, b.example")
    with _client("b.example") as client:
        assert client.get("/api/recipes").status_code == 200


def test_a_proxied_request_is_judged_on_the_clients_host():
    """The standby forwards the client's own Host in a signed header; a name
    the leader does not know is refused there too."""
    from spark_pulse import host_guard

    assert host_guard.host_is_allowed("evil.example") is False
    assert host_guard.host_is_allowed("10.0.0.5:8100") is True


# ── auth_enabled is read like every other flag ──────────────────────────────


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "TRUE"])
def test_truthy_spellings_turn_auth_on(monkeypatch, value):
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", value)
    assert config.auth_enabled is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", ""])
def test_falsy_spellings_leave_auth_off(monkeypatch, value):
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", value)
    assert config.auth_enabled is False
    assert_auth_config_complete()


def test_an_unknown_value_is_refused_at_start_and_never_reads_as_off(monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "enabled")
    assert config.auth_enabled is True
    with pytest.raises(AuthConfigError, match="not a recognised value"):
        create_app()


def test_the_dev_server_origins_are_trusted_only_in_simulation(monkeypatch):
    origins = config.cors_allowed_origins
    assert f"http://localhost:{config.webui_port}" in origins
    assert "http://localhost:3000" not in origins or config.webui_port == 3000
    assert "http://localhost:5173" not in origins
    monkeypatch.setenv("SIMULATION_MODE", "1")
    assert "http://localhost:5173" in config.cors_allowed_origins


# ── Sign-in allowlist ───────────────────────────────────────────────────────


def test_no_allowlist_lets_everyone_in():
    assert signin_policy.allowed({"sub": "anyone"}) is True


def test_allowlist_by_subject_email_and_group(monkeypatch):
    monkeypatch.setitem(
        config._data,
        "auth_allow",
        {"subjects": ["s-1"], "emails": ["Op@x.test"], "groups": ["ops"]},
    )
    assert signin_policy.allowed({"sub": "s-1"})
    assert signin_policy.allowed(
        {"sub": "s-2", "email": "op@x.test", "email_verified": True}
    )
    assert not signin_policy.allowed(
        {"sub": "s-2", "email": "op@x.test", "email_verified": False}
    )
    assert not signin_policy.allowed({"sub": "s-2", "email": "op@x.test"})
    assert signin_policy.allowed({"sub": "s-3", "groups": ["dev", "ops"]})
    assert not signin_policy.allowed({"sub": "s-3", "groups": ["dev"]})


def test_the_verified_flag_comes_from_the_document_the_address_came_from():
    identity = signin_policy.identity_from(
        {"sub": "s"}, {"email": "a@x.test", "email_verified": True}
    )
    assert identity["email_verified"] is True
    identity = signin_policy.identity_from(
        {"sub": "s", "email": "a@x.test"}, {"email": "a@x.test", "email_verified": True}
    )
    assert identity["email_verified"] is False


def test_a_revoked_account_loses_its_mcp_token(monkeypatch):
    tokens = oauth_store.issue_tokens(
        client_id="c",
        scope="mcp",
        resource="http://testserver/mcp",
        user={"sub": "s-1"},
    )
    from starlette.requests import Request

    from spark_pulse import oauth

    scope = {
        "type": "http",
        "headers": [
            (b"authorization", f"Bearer {tokens['access_token']}".encode()),
            (b"host", b"testserver"),
        ],
        "scheme": "http",
        "server": ("testserver", 80),
        "path": "/mcp",
        "query_string": b"",
    }
    assert oauth.bearer_principal(Request(scope)) is not None
    monkeypatch.setitem(config._data, "auth_allow", {"subjects": ["someone-else"]})
    assert oauth.bearer_principal(Request(scope)) is None


@pytest.fixture(scope="module")
def oidc_server():
    with oidc_provider_mock.run_server_in_thread() as server:
        yield f"http://localhost:{server.server_port}"


def _sign_in(client: TestClient, oidc_server: str):
    httpx.put(
        f"{oidc_server}/users/alice%40example.com",
        json={"email": "alice@example.com", "sub": "alice@example.com"},
    )
    login = client.get("/auth/login", follow_redirects=False)
    auth_url = login.headers["location"]
    answered = httpx.post(
        auth_url, data={"sub": "alice@example.com"}, follow_redirects=False
    )
    query = parse_qs(urlparse(answered.headers["location"]).query)
    return client.get(
        f"/auth/callback?code={query['code'][0]}&state={query['state'][0]}",
        follow_redirects=False,
    )


def _oidc_app(monkeypatch, oidc_server):
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    monkeypatch.setitem(config._data, "oidc_provider_url", oidc_server)
    monkeypatch.setitem(config._data, "oidc_client_id", "test-client")
    monkeypatch.setitem(config._data, "oidc_client_secret", "test-secret")
    return TestClient(create_app(), raise_server_exceptions=False)


def test_the_callback_refuses_an_account_the_allowlist_does_not_name(
    monkeypatch, oidc_server
):
    client = _oidc_app(monkeypatch, oidc_server)
    monkeypatch.setitem(config._data, "auth_allow", {"subjects": ["someone-else"]})
    response = _sign_in(client, oidc_server)
    assert response.status_code == 403
    assert "auth_allow" in response.json()["detail"]


def test_the_callback_lets_a_named_account_in_and_stores_no_refresh_token(
    monkeypatch, oidc_server
):
    client = _oidc_app(monkeypatch, oidc_server)
    monkeypatch.setitem(config._data, "auth_allow", {"subjects": ["alice@example.com"]})
    response = _sign_in(client, oidc_server)
    assert response.status_code == 302
    cookie = response.cookies.get("token")
    stored = sessions.get(cookie)
    assert stored["refresh_token"] == ""
    assert stored["user"]["sub"] == "alice@example.com"


# ── MCP refresh family lifetime ─────────────────────────────────────────────


def test_a_refresh_family_ends_ninety_days_after_it_began(monkeypatch):
    first = oauth_store.issue_tokens(client_id="c", scope="mcp", resource="r", user={})
    refresh = first["refresh_token"]
    # Rotated inside the window: fine, and the family keeps its start.
    rotated = oauth_store.rotate_refresh(refresh, "c")
    assert isinstance(rotated, dict)
    later = time.time() + oauth_store.FAMILY_SECONDS + 10
    monkeypatch.setattr(oauth_store.time, "time", lambda: later)
    # Bypass the 30-day token expiry: the family bound is what is under test.
    from spark_pulse.db import session_scope

    with session_scope() as db:
        for row in db.query(oauth_store.OAuthToken).all():
            row.expires_at = later + 100
    outcome = oauth_store.rotate_refresh(rotated["refresh_token"], "c")
    assert isinstance(outcome, str) and "lifetime" in outcome


def test_no_token_outlives_its_family():
    tokens = oauth_store.issue_tokens(client_id="c", scope="mcp", resource="r", user={})
    from spark_pulse.db import session_scope

    with session_scope() as db:
        ends = max(r.expires_at for r in db.query(oauth_store.OAuthToken).all())
    assert ends <= time.time() + oauth_store.REFRESH_TOKEN_SECONDS + 1
    assert tokens["refresh_token"]


# ── Session ids at rest ─────────────────────────────────────────────────────


def test_the_table_never_holds_the_cookie_value():
    cookie = sessions.create(user={"sub": "a"}, expires_at=time.time() + 60)
    from spark_pulse.db import session_scope

    with session_scope() as db:
        keys = [r.token for r in db.query(sessions.Session).all()]
    assert cookie not in keys
    assert sessions.digest(cookie) in keys
    assert sessions.get(cookie) is not None
    # A stored digest is not itself a cookie.
    assert sessions.get(sessions.digest(cookie)) is None


def test_a_session_stored_before_hashing_is_rekeyed_on_first_use():
    from spark_pulse.db import session_scope

    legacy = "legacy-cookie-value-of-forty-three-characters"
    with session_scope() as db:
        db.add(
            sessions.Session(
                token=legacy,
                refresh_token="provider-refresh",
                expires_at=time.time() + 60,
                user={"sub": "old"},
            )
        )
    assert sessions.get(legacy)["user"]["sub"] == "old"
    with session_scope() as db:
        rows = {r.token: r for r in db.query(sessions.Session).all()}
    assert legacy not in rows
    assert rows[sessions.digest(legacy)].refresh_token == ""


# ── Config directory permissions ────────────────────────────────────────────


def test_existing_credential_files_are_tightened(tmp_path):
    from spark_pulse.tools.atomic_json import harden_config_dir

    root = tmp_path / "cfg"
    root.mkdir()
    os.chmod(root, 0o755)
    for name in ("secrets.json", "settings.json", "registries.yaml"):
        (root / name).write_text("{}")
        os.chmod(root / name, 0o644)
    changed = harden_config_dir(root)
    assert len(changed) == 4
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "registries.yaml").stat().st_mode) == 0o600
    assert harden_config_dir(root) == []


def test_registries_are_written_owner_only(tmp_path, monkeypatch):
    import spark_pulse.tools.oci_registry as oci

    target = tmp_path / "new" / "registries.yaml"
    monkeypatch.setattr(oci, "REGISTRIES_CONFIG", target)
    oci._save_registries([{"name": "r", "url": "https://r.example"}])
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700


# ── Redaction ───────────────────────────────────────────────────────────────


def test_credential_flags_and_key_names_are_redacted():
    from spark_pulse.tools import redaction

    assert redaction.is_secret_env("NGC_KEY")
    assert redaction.is_secret_env("OPENAI_AUTH")
    assert not redaction.is_secret_env("AUTHOR")
    script = "vllm serve m --api-key sk-1 --hf-token=abc --kv-cache-dtype fp8 --port 1"
    out = redaction.redact_script(script)
    assert "sk-1" not in out and "abc" not in out
    assert "--kv-cache-dtype fp8" in out and "--port 1" in out
    assert "--api-key-file /x" in redaction.redact_script("serve --api-key-file /x")


# ── Review follow-ups ───────────────────────────────────────────────────────


def test_taking_someone_off_auth_allow_ends_their_open_session(
    monkeypatch, oidc_server
):
    client = _oidc_app(monkeypatch, oidc_server)
    monkeypatch.setitem(config._data, "auth_allow", {"subjects": ["alice@example.com"]})
    cookie = _sign_in(client, oidc_server).cookies.get("token")
    client.cookies.set("token", cookie)
    assert client.get("/auth/me").status_code == 200
    monkeypatch.setitem(config._data, "auth_allow", {"subjects": ["someone-else"]})
    assert client.get("/auth/me").status_code == 401


@pytest.mark.parametrize(
    "host", ["spark", "spark.local", "box.lan", "nas.home.arpa", "x.internal"]
)
def test_single_label_and_private_suffix_names_keep_working(host):
    with _client(host) as client:
        assert client.get("/api/recipes").status_code == 200


def test_a_refused_host_is_logged_once_with_the_setting_to_add(caplog):
    from spark_pulse import host_guard

    host_guard._logged.clear()
    with caplog.at_level("WARNING"):
        with _client("pulse.corp.example") as client:
            body = client.get("/api/recipes").json()["detail"]
            client.get("/api/recipes")
    assert '"allowed_hosts": ["pulse.corp.example"]' in body
    lines = [r for r in caplog.records if "pulse.corp.example" in r.getMessage()]
    assert len(lines) == 1


def test_auth_enabled_null_reads_as_off(monkeypatch):
    monkeypatch.setitem(config._data, "auth_enabled", None)
    assert config.auth_enabled is False
    assert_auth_config_complete()


def test_a_legacy_family_is_stamped_on_its_first_rotation(monkeypatch):
    """A family issued before names carried their start must not restart its
    90 days on every rotation."""
    from spark_pulse.db import session_scope

    old = time.time() - oauth_store.FAMILY_SECONDS - 100
    refresh = oauth_store.new_secret()
    with session_scope() as db:
        db.add(
            oauth_store.OAuthToken(
                token_hash=oauth_store.digest(refresh),
                kind="refresh",
                client_id="c",
                family="deadbeef" * 4,
                scope="mcp",
                resource="r",
                user={},
                expires_at=time.time() + 1000,
                created_at=old,
            )
        )
    outcome = oauth_store.rotate_refresh(refresh, "c")
    assert isinstance(outcome, str) and "lifetime" in outcome


def test_a_young_legacy_family_gets_its_stamp_and_rotates():
    from spark_pulse.db import session_scope

    refresh = oauth_store.new_secret()
    born = time.time() - 3600
    with session_scope() as db:
        db.add(
            oauth_store.OAuthToken(
                token_hash=oauth_store.digest(refresh),
                kind="refresh",
                client_id="c",
                family="cafebabe" * 4,
                scope="mcp",
                resource="r",
                user={},
                expires_at=time.time() + 1000,
                created_at=born,
            )
        )
    rotated = oauth_store.rotate_refresh(refresh, "c")
    assert isinstance(rotated, dict)
    with session_scope() as db:
        families = {r.family for r in db.query(oauth_store.OAuthToken).all()}
    assert len(families) == 1
    assert next(iter(families)).startswith(f"{int(born)}.")


def test_two_requests_with_the_same_old_cookie_both_succeed():
    import threading

    from spark_pulse.db import session_scope

    legacy = "legacy-cookie-value-of-forty-three-characters"
    with session_scope() as db:
        db.add(
            sessions.Session(
                token=legacy, expires_at=time.time() + 60, user={"sub": "old"}
            )
        )
    results: list = []
    barrier = threading.Barrier(8)

    def hit():
        barrier.wait()
        try:
            results.append(sessions.get(legacy))
        except Exception as exc:  # pragma: no cover
            results.append(exc)

    threads = [threading.Thread(target=hit) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert all(isinstance(r, dict) for r in results), results
    assert sessions.get(legacy)["user"]["sub"] == "old"


def test_an_existing_runs_intent_hash_is_unchanged_by_the_wider_name_rule():
    """Pinned: a recorded run keeps its hash (and its footprints)."""
    from spark_pulse.tools import intent as intent_module
    from spark_pulse.tools.redaction import is_secret_env_legacy

    class _Probe(intent_module.RunIntent):
        pass

    payload = {"env": {"NGC_KEY": "a", "HF_TOKEN": "b", "OTHER": "c"}}
    legacy = intent_module._redacted(payload, is_secret_env_legacy)
    assert legacy["env"]["NGC_KEY"] == "a"  # the old rule did not cover it
    assert legacy["env"]["HF_TOKEN"] == "[REDACTED]"
    shown = intent_module._redacted(payload)
    assert shown["env"]["NGC_KEY"] == "[REDACTED]"


def test_list_form_and_continued_flags_are_redacted_and_prose_is_not():
    from spark_pulse.tools import redaction

    assert redaction.redact_flag_args(["--api-key", "X", "--port", "1"]) == [
        "--api-key",
        "[REDACTED]",
        "--port",
        "1",
    ]
    assert redaction.redact_flag_args(["--hf-token=zz"]) == ["--hf-token=[REDACTED]"]
    out = redaction.redact_script("vllm \\\n --api-key \\\n SECRET9 \\\n --port 1")
    assert "SECRET9" not in out and "--port 1" in out
    assert redaction.redact_script("a non-auth failure") == "a non-auth failure"


def test_harden_defaults_to_the_config_directory_and_private_dir_is_opt_in(
    tmp_path,
):
    from spark_pulse.tools.atomic_json import harden_config_dir, write_text_atomic

    write_text_atomic(tmp_path / "plain" / "f.txt", "x", mode=0o600)
    assert stat.S_IMODE((tmp_path / "plain").stat().st_mode) != 0o700
    write_text_atomic(tmp_path / "cfg" / "f.txt", "x", mode=0o600, private_dir=True)
    assert stat.S_IMODE((tmp_path / "cfg").stat().st_mode) == 0o700
    # The default is derived from the config paths (patched to tmp_path here).
    os.chmod(tmp_path, 0o755)
    assert str(tmp_path) in harden_config_dir()
