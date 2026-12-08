"""OAuth 2.1 for the MCP endpoint, as the MCP authorization spec describes it.

A client finds the protected-resource metadata from the 401, the
authorization server from that, registers (or presents a metadata document),
sends the operator through sign-in and consent with PKCE and a ``resource``,
and redeems the code for tokens bound to /mcp. Every step is here, end to end,
against the app — and so is every way each step refuses.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from spark_pulse import oauth, oauth_store, sessions
from spark_pulse.app import create_app
from spark_pulse.config import config

BASE = "http://testserver"
RESOURCE = f"{BASE}/mcp"
REDIRECT = "http://127.0.0.1:33418/callback"
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
LEGACY = {"MCP-Protocol-Version": "2025-11-25"}


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


@pytest.fixture
def app_client(monkeypatch):
    """Auth on, flipped after the app is built (which skips the start-up OIDC
    completeness check), no static MCP token."""
    with TestClient(create_app(), follow_redirects=False) as client:
        monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
        yield client


@pytest.fixture
def signed_in(app_client):
    """The same client with an operator's session cookie."""
    token = sessions.create(
        expires_at=time.time() + 3600,
        user={"sub": "op-1", "email": "op@example.test"},
    )
    app_client.cookies.set("token", token)
    return app_client


def register(client, **extra) -> dict:
    body = {"client_name": "Test Client", "redirect_uris": [REDIRECT], **extra}
    response = client.post("/oauth/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def authorize_params(client_id: str, challenge: str, **extra) -> dict:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": "mcp",
        "resource": RESOURCE,
        "state": "xyz",
        **extra,
    }


def consent(client, params: dict, decision: str = "allow"):
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    request_id = page.text.split('name="request_id" value="')[1].split('"')[0]
    return client.post(
        "/oauth/authorize", data={"request_id": request_id, "decision": decision}
    )


def code_from(response) -> dict:
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(REDIRECT)
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


def full_flow(client) -> tuple[dict, dict]:
    registered = register(client)
    verifier, challenge = pkce()
    answer = code_from(
        consent(client, authorize_params(registered["client_id"], challenge))
    )
    tokens = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": answer["code"],
            "redirect_uri": REDIRECT,
            "client_id": registered["client_id"],
            "code_verifier": verifier,
            "resource": RESOURCE,
        },
    )
    assert tokens.status_code == 200, tokens.text
    return registered, tokens.json()


def mcp(client, token: str | None):
    headers = dict(LEGACY)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # No cookie: an MCP client has none.
    saved = dict(client.cookies)
    client.cookies.clear()
    try:
        return client.post("/mcp", json=TOOLS_LIST, headers=headers)
    finally:
        for key, value in saved.items():
            client.cookies.set(key, value)


# ── Discovery ────────────────────────────────────────────────────────────────


class TestDiscovery:
    def test_a_401_points_at_the_resource_metadata(self, app_client):
        response = mcp(app_client, None)
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer ")
        assert (
            f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'
            in challenge
        )
        assert 'scope="mcp"' in challenge
        assert "error=" not in challenge, "no token presented is not invalid_token"

    def test_a_bad_token_is_invalid_token(self, app_client):
        response = mcp(app_client, "not-one-of-ours")
        assert response.status_code == 401
        assert 'error="invalid_token"' in response.headers["www-authenticate"]

    @pytest.mark.parametrize(
        "path",
        [
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-protected-resource",
        ],
    )
    def test_protected_resource_metadata(self, app_client, path):
        document = app_client.get(path).json()
        assert document["resource"] == RESOURCE
        assert document["authorization_servers"] == [BASE]
        assert document["scopes_supported"] == ["mcp"]

    def test_metadata_for_another_path_is_404(self, app_client):
        response = app_client.get("/.well-known/oauth-protected-resource/elsewhere")
        assert response.status_code == 404

    def test_authorization_server_metadata(self, app_client):
        document = app_client.get("/.well-known/oauth-authorization-server").json()
        assert document["issuer"] == BASE
        assert document["code_challenge_methods_supported"] == ["S256"]
        assert document["client_id_metadata_document_supported"] is True
        assert document["authorization_response_iss_parameter_supported"] is True
        for key in ("authorization", "token", "registration", "revocation"):
            assert document[f"{key}_endpoint"].startswith(BASE + "/oauth/")

    def test_external_url_is_the_issuer_behind_a_proxy(self, app_client, monkeypatch):
        monkeypatch.setitem(config._data, "external_url", "https://spark.example")
        document = app_client.get("/.well-known/oauth-authorization-server").json()
        assert document["issuer"] == "https://spark.example"
        resource = app_client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert resource["resource"] == "https://spark.example/mcp"

    def test_with_auth_off_none_of_it_exists_and_mcp_is_open(self, monkeypatch):
        with TestClient(create_app()) as client:
            assert (
                client.get("/.well-known/oauth-authorization-server").status_code == 404
            )
            assert client.post("/oauth/register", json={}).status_code == 404
            assert (
                client.post("/mcp", json=TOOLS_LIST, headers=LEGACY).status_code == 200
            )


# ── Registration ─────────────────────────────────────────────────────────────


class TestRegistration:
    def test_a_public_client_gets_an_id_and_no_secret(self, app_client):
        registered = register(app_client)
        assert registered["client_id"].startswith("sp-")
        assert "client_secret" not in registered
        assert registered["token_endpoint_auth_method"] == "none"

    def test_a_confidential_client_gets_a_secret_held_only_hashed(self, app_client):
        registered = register(
            app_client, token_endpoint_auth_method="client_secret_post"
        )
        assert registered["client_secret"]
        from spark_pulse.db import session_scope

        with session_scope() as db:
            row = db.get(oauth_store.OAuthClient, registered["client_id"])
            assert row.client_secret_hash != registered["client_secret"]
            assert row.client_secret_hash == oauth_store.digest(
                registered["client_secret"]
            )

    @pytest.mark.parametrize(
        "uris",
        [
            [],
            "http://127.0.0.1/cb",
            ["http://evil.example/cb"],
            ["javascript:alert(1)"],
            ["https://ok.example/cb#frag"],
            [42],
        ],
    )
    def test_bad_redirect_uris_are_refused(self, app_client, uris):
        response = app_client.post("/oauth/register", json={"redirect_uris": uris})
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_redirect_uri"

    @pytest.mark.parametrize(
        "extra",
        [
            {"token_endpoint_auth_method": "private_key_jwt"},
            {"grant_types": ["client_credentials"]},
            {"response_types": ["token"]},
            {"scope": "admin"},
        ],
    )
    def test_unsupported_metadata_is_refused(self, app_client, extra):
        body = {"redirect_uris": [REDIRECT], **extra}
        response = app_client.post("/oauth/register", json=body)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_client_metadata"

    def test_a_body_that_is_not_an_object_is_refused(self, app_client):
        assert app_client.post("/oauth/register", content=b"nope").status_code == 400
        assert app_client.post("/oauth/register", json=[1]).status_code == 400

    def test_registration_is_bounded(self, app_client, monkeypatch):
        monkeypatch.setattr(oauth, "MAX_REGISTERED_CLIENTS", 1)
        register(app_client)
        response = app_client.post(
            "/oauth/register", json={"redirect_uris": [REDIRECT]}
        )
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_request"

    @pytest.mark.parametrize(
        "body",
        [
            {"redirect_uris": [REDIRECT] * 11},
            {"redirect_uris": ["http://127.0.0.1/" + "x" * 2001]},
            {"redirect_uris": [REDIRECT], "client_name": "x" * 20000},
        ],
    )
    def test_a_registration_is_bounded_in_size(self, app_client, body):
        assert app_client.post("/oauth/register", json=body).status_code == 400

    def test_unused_registrations_are_forgotten(self, app_client, monkeypatch):
        """Registration is open to anyone, so a table that only grows is a
        table a script can fill: a client nobody holds a live token for is
        forgotten after a day, and its slot is free again."""
        monkeypatch.setattr(oauth, "MAX_REGISTERED_CLIENTS", 1)
        old = register(app_client)
        # A day on: the cut-off moved past the old registration.
        monkeypatch.setattr(oauth, "UNUSED_CLIENT_SECONDS", -10)
        fresh = app_client.post("/oauth/register", json={"redirect_uris": [REDIRECT]})
        assert fresh.status_code == 201
        assert oauth_store.get_client(old["client_id"]) is None

    def test_a_client_with_a_live_grant_is_kept(self, signed_in):
        registered, _tokens = full_flow(signed_in)
        assert oauth_store.forget_unused_clients(time.time() + 10) == 0
        assert oauth_store.get_client(registered["client_id"]) is not None

    def test_a_cross_origin_registration_is_allowed(self, app_client):
        """A browser-based client registers from its own origin, and no cookie
        authorizes registration, so the CSRF origin check has nothing to guard."""
        response = app_client.post(
            "/oauth/register",
            json={"redirect_uris": ["https://client.example/cb"]},
            headers={"Origin": "https://client.example"},
        )
        assert response.status_code == 201


class TestRedirectRules:
    @pytest.mark.parametrize(
        ("uri", "ok"),
        [
            ("https://client.example/cb", True),
            ("http://127.0.0.1:9/cb", True),
            ("http://localhost/cb", True),
            ("http://[::1]:5/cb", True),
            ("com.example.app:/oauth", True),
            ("http://client.example/cb", False),
            ("https:///cb", False),
            ("data:text/html,x", False),
            ("nocolon", False),
        ],
    )
    def test_acceptable(self, uri, ok):
        assert oauth.redirect_uri_acceptable(uri) is ok

    def test_a_loopback_redirect_may_use_any_port(self):
        registered = ["http://127.0.0.1/callback"]
        assert oauth.redirect_uri_matches(registered, "http://127.0.0.1:5555/callback")
        assert not oauth.redirect_uri_matches(registered, "http://127.0.0.1:5/other")
        assert not oauth.redirect_uri_matches(registered, "http://localhost:5/callback")

    def test_anything_else_matches_exactly(self):
        registered = ["https://client.example/cb"]
        assert oauth.redirect_uri_matches(registered, "https://client.example/cb")
        assert not oauth.redirect_uri_matches(registered, "https://client.example/cb2")
        assert not oauth.redirect_uri_matches(
            registered, "https://client.example:8443/cb"
        )


# ── The whole flow ───────────────────────────────────────────────────────────


class TestFlow:
    def test_a_token_from_the_flow_opens_mcp_and_the_tools_work(self, signed_in):
        _registered, tokens = full_flow(signed_in)
        assert tokens["token_type"] == "Bearer"
        assert tokens["expires_in"] == oauth_store.ACCESS_TOKEN_SECONDS
        assert tokens["scope"] == "mcp"
        response = mcp(signed_in, tokens["access_token"])
        assert response.status_code == 200
        assert response.json()["result"]["tools"]

        # A tool call, which is an inner REST request, works as well.
        headers = {**LEGACY, "Authorization": f"Bearer {tokens['access_token']}"}
        signed_in.cookies.clear()
        called = signed_in.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_config", "arguments": {}},
            },
            headers=headers,
        )
        assert called.status_code == 200
        assert called.json()["result"]["isError"] is False

    def test_an_access_token_does_not_open_the_rest_api(self, signed_in):
        _registered, tokens = full_flow(signed_in)
        signed_in.cookies.clear()
        response = signed_in.get(
            "/api/settings",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert response.status_code == 401

    def test_the_redirect_carries_state_and_iss(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        answer = code_from(
            consent(signed_in, authorize_params(registered["client_id"], challenge))
        )
        assert answer["state"] == "xyz"
        assert answer["iss"] == BASE

    def test_signing_in_returns_to_the_consent_page(self, app_client):
        registered = register(app_client)
        _verifier, challenge = pkce()
        response = app_client.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        assert response.status_code == 302
        location = response.headers["location"]
        assert location.startswith("/auth/login?next=")
        assert "%2Foauth%2Fauthorize" in location

    def test_the_consent_page_names_the_client_and_cannot_be_framed(self, signed_in):
        registered = register(signed_in, client_name="<b>Claude</b>")
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        assert "&lt;b&gt;Claude&lt;/b&gt;" in page.text
        assert "<b>Claude</b>" not in page.text
        assert page.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]

    def test_deny_sends_access_denied(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        answer = code_from(
            consent(
                signed_in, authorize_params(registered["client_id"], challenge), "deny"
            )
        )
        assert answer["error"] == "access_denied"
        assert "code" not in answer

    def test_an_approval_is_good_once_and_for_the_session_that_saw_it(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        request_id = page.text.split('name="request_id" value="')[1].split('"')[0]

        other = sessions.create(expires_at=time.time() + 3600, user={"sub": "intruder"})
        mine = signed_in.cookies.get("token")
        signed_in.cookies.set("token", other)
        stolen = signed_in.post(
            "/oauth/authorize", data={"request_id": request_id, "decision": "allow"}
        )
        assert stolen.status_code == 400

        signed_in.cookies.set("token", mine)
        again = signed_in.post(
            "/oauth/authorize", data={"request_id": request_id, "decision": "allow"}
        )
        assert again.status_code == 400, "the attempt above consumed it"

    def test_a_cross_site_approval_is_refused(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        request_id = page.text.split('name="request_id" value="')[1].split('"')[0]
        response = signed_in.post(
            "/oauth/authorize",
            data={"request_id": request_id, "decision": "allow"},
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403


class TestAuthorizeRefusals:
    def test_missing_client_or_redirect_is_a_page(self, signed_in):
        response = signed_in.get("/oauth/authorize", params={"client_id": "x"})
        assert response.status_code == 400
        assert "text/html" in response.headers["content-type"]

    def test_an_unknown_client_is_a_page_never_a_redirect(self, signed_in):
        _verifier, challenge = pkce()
        response = signed_in.get(
            "/oauth/authorize", params=authorize_params("sp-nobody", challenge)
        )
        assert response.status_code == 400
        assert "location" not in response.headers

    def test_an_unregistered_redirect_is_a_page_never_a_redirect(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        params = authorize_params(
            registered["client_id"], challenge, redirect_uri="https://evil.example/cb"
        )
        response = signed_in.get("/oauth/authorize", params=params)
        assert response.status_code == 400
        assert "location" not in response.headers

    @pytest.mark.parametrize(
        ("change", "error"),
        [
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"code_challenge": ""}, "invalid_request"),
            ({"scope": "admin"}, "invalid_scope"),
            ({"resource": "https://elsewhere.example/mcp"}, "invalid_target"),
        ],
    )
    def test_a_bad_request_is_an_error_at_the_redirect(self, signed_in, change, error):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        params = authorize_params(registered["client_id"], challenge, **change)
        answer = code_from(signed_in.get("/oauth/authorize", params=params))
        assert answer["error"] == error
        assert answer["state"] == "xyz"
        assert answer["iss"] == BASE

    def test_resource_defaults_to_this_endpoint(self, signed_in):
        registered = register(signed_in)
        verifier, challenge = pkce()
        params = authorize_params(registered["client_id"], challenge)
        params.pop("resource")
        answer = code_from(consent(signed_in, params))
        tokens = signed_in.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": answer["code"],
                "redirect_uri": REDIRECT,
                "client_id": registered["client_id"],
                "code_verifier": verifier,
            },
        ).json()
        assert mcp(signed_in, tokens["access_token"]).status_code == 200


# ── The token endpoint ───────────────────────────────────────────────────────


class TestToken:
    def _code(self, client, **extra):
        registered = register(client, **extra)
        verifier, challenge = pkce()
        answer = code_from(
            consent(client, authorize_params(registered["client_id"], challenge))
        )
        return registered, verifier, answer["code"]

    def _redeem(self, client, registered, verifier, code, **override):
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": registered["client_id"],
            "code_verifier": verifier,
            **override,
        }
        return client.post(
            "/oauth/token", data={k: v for k, v in data.items() if v is not None}
        )

    def test_a_code_is_good_once(self, signed_in):
        registered, verifier, code = self._code(signed_in)
        assert self._redeem(signed_in, registered, verifier, code).status_code == 200
        second = self._redeem(signed_in, registered, verifier, code)
        assert second.status_code == 400
        assert second.json()["error"] == "invalid_grant"

    def test_a_wrong_verifier_is_refused(self, signed_in):
        registered, _verifier, code = self._code(signed_in)
        response = self._redeem(signed_in, registered, "x" * 50, code)
        assert response.json()["error"] == "invalid_grant"

    def test_a_wrong_redirect_uri_is_refused(self, signed_in):
        registered, verifier, code = self._code(signed_in)
        response = self._redeem(
            signed_in, registered, verifier, code, redirect_uri="http://127.0.0.1/x"
        )
        assert response.json()["error"] == "invalid_grant"

    def test_another_clients_code_is_refused(self, signed_in):
        _registered, verifier, code = self._code(signed_in)
        other = register(signed_in)
        response = self._redeem(signed_in, other, verifier, code)
        assert response.json()["error"] == "invalid_grant"

    def test_an_expired_code_is_refused(self, signed_in, monkeypatch):
        registered, verifier, code = self._code(signed_in)
        later = time.time() + oauth_store.CODE_SECONDS + 1
        monkeypatch.setattr(oauth_store.time, "time", lambda: later)
        response = self._redeem(signed_in, registered, verifier, code)
        assert response.json()["error"] == "invalid_grant"

    def test_a_token_for_another_resource_is_refused(self, signed_in):
        registered, verifier, code = self._code(signed_in)
        response = self._redeem(
            signed_in, registered, verifier, code, resource="https://elsewhere/mcp"
        )
        assert response.json()["error"] == "invalid_target"

    def test_an_unknown_client_is_401(self, signed_in):
        response = signed_in.post(
            "/oauth/token",
            data={"grant_type": "authorization_code", "client_id": "nope"},
        )
        assert response.status_code == 401
        assert response.json()["error"] == "invalid_client"

    def test_no_client_id_is_401(self, signed_in):
        response = signed_in.post("/oauth/token", data={"grant_type": "refresh_token"})
        assert response.status_code == 401

    def test_an_unsupported_grant(self, signed_in):
        registered = register(signed_in)
        response = signed_in.post(
            "/oauth/token",
            data={"grant_type": "password", "client_id": registered["client_id"]},
        )
        assert response.json()["error"] == "unsupported_grant_type"

    def test_a_confidential_client_must_authenticate(self, signed_in):
        registered, verifier, code = self._code(
            signed_in, token_endpoint_auth_method="client_secret_post"
        )
        refused = self._redeem(signed_in, registered, verifier, code)
        assert refused.status_code == 401
        allowed = self._redeem(
            signed_in,
            registered,
            verifier,
            code,
            client_secret=registered["client_secret"],
        )
        assert allowed.status_code == 200

    def test_client_secret_basic(self, signed_in):
        registered, verifier, code = self._code(
            signed_in, token_endpoint_auth_method="client_secret_basic"
        )
        credentials = base64.b64encode(
            f"{registered['client_id']}:{registered['client_secret']}".encode()
        ).decode()
        response = signed_in.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
            headers={"Authorization": f"Basic {credentials}"},
        )
        assert response.status_code == 200
        bad = signed_in.post(
            "/oauth/token",
            data={"grant_type": "authorization_code"},
            headers={"Authorization": "Basic !!!"},
        )
        assert bad.status_code == 401

    def test_token_responses_are_not_cached(self, signed_in):
        _registered, _tokens = full_flow(signed_in)
        registered, verifier, code = self._code(signed_in)
        response = self._redeem(signed_in, registered, verifier, code)
        assert response.headers["cache-control"] == "no-store"


class TestRefresh:
    def _refresh(self, client, client_id, refresh_token):
        return client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
        )

    def test_a_refresh_rotates_and_retires_the_old_pair(self, signed_in):
        registered, tokens = full_flow(signed_in)
        fresh = self._refresh(
            signed_in, registered["client_id"], tokens["refresh_token"]
        )
        assert fresh.status_code == 200
        new = fresh.json()
        assert new["refresh_token"] != tokens["refresh_token"]
        assert mcp(signed_in, new["access_token"]).status_code == 200
        assert mcp(signed_in, tokens["access_token"]).status_code == 401

    def test_a_replayed_refresh_token_revokes_the_whole_grant(self, signed_in):
        registered, tokens = full_flow(signed_in)
        new = self._refresh(
            signed_in, registered["client_id"], tokens["refresh_token"]
        ).json()
        replay = self._refresh(
            signed_in, registered["client_id"], tokens["refresh_token"]
        )
        assert replay.json()["error"] == "invalid_grant"
        assert mcp(signed_in, new["access_token"]).status_code == 401
        after = self._refresh(signed_in, registered["client_id"], new["refresh_token"])
        assert after.status_code == 400

    def test_another_clients_refresh_token_is_refused(self, signed_in):
        _registered, tokens = full_flow(signed_in)
        other = register(signed_in)
        response = self._refresh(signed_in, other["client_id"], tokens["refresh_token"])
        assert response.json()["error"] == "invalid_grant"

    def test_an_access_token_is_not_a_refresh_token(self, signed_in):
        registered, tokens = full_flow(signed_in)
        response = self._refresh(
            signed_in, registered["client_id"], tokens["access_token"]
        )
        assert response.json()["error"] == "invalid_grant"

    def test_an_expired_refresh_token(self, signed_in, monkeypatch):
        registered, tokens = full_flow(signed_in)
        later = time.time() + oauth_store.REFRESH_TOKEN_SECONDS + 1
        monkeypatch.setattr(oauth_store.time, "time", lambda: later)
        response = self._refresh(
            signed_in, registered["client_id"], tokens["refresh_token"]
        )
        assert response.json()["error"] == "invalid_grant"

    def test_an_expired_access_token_is_refused(self, signed_in, monkeypatch):
        _registered, tokens = full_flow(signed_in)
        later = time.time() + oauth_store.ACCESS_TOKEN_SECONDS + 1
        monkeypatch.setattr(oauth_store.time, "time", lambda: later)
        assert mcp(signed_in, tokens["access_token"]).status_code == 401


class TestRevocation:
    def test_revoking_a_refresh_token_ends_the_grant(self, signed_in):
        registered, tokens = full_flow(signed_in)
        response = signed_in.post(
            "/oauth/revoke",
            data={
                "token": tokens["refresh_token"],
                "client_id": registered["client_id"],
            },
        )
        assert response.status_code == 200
        assert mcp(signed_in, tokens["access_token"]).status_code == 401

    def test_revoking_an_access_token(self, signed_in):
        registered, tokens = full_flow(signed_in)
        signed_in.post(
            "/oauth/revoke",
            data={
                "token": tokens["access_token"],
                "client_id": registered["client_id"],
            },
        )
        assert mcp(signed_in, tokens["access_token"]).status_code == 401

    def test_an_unknown_token_is_still_200(self, signed_in):
        registered = register(signed_in)
        response = signed_in.post(
            "/oauth/revoke",
            data={"token": "nope", "client_id": registered["client_id"]},
        )
        assert response.status_code == 200

    def test_revocation_needs_a_client(self, signed_in):
        assert signed_in.post("/oauth/revoke", data={"token": "x"}).status_code == 401


class TestGrants:
    def test_the_operator_sees_and_disconnects_a_client(self, signed_in):
        registered, tokens = full_flow(signed_in)
        listed = signed_in.get("/api/oauth/grants").json()
        assert listed["enabled"] is True
        assert [g["client_id"] for g in listed["grants"]] == [registered["client_id"]]
        assert listed["grants"][0]["client_name"] == "Test Client"
        assert listed["grants"][0]["user"] == "op@example.test"

        gone = signed_in.delete(f"/api/oauth/grants/{registered['client_id']}")
        assert gone.status_code == 200
        assert mcp(signed_in, tokens["access_token"]).status_code == 401
        assert signed_in.get("/api/oauth/grants").json()["grants"] == []
        again = signed_in.delete(f"/api/oauth/grants/{registered['client_id']}")
        assert again.status_code == 404

    def test_disconnecting_one_users_grant_leaves_the_others(self, signed_in):
        """A metadata-document client is one id shared by every user of it:
        the row the operator clicked is the one that goes."""
        registered = register(signed_in)
        for sub in ("op-1", "op-2"):
            oauth_store.issue_tokens(
                client_id=registered["client_id"],
                scope="mcp",
                resource=RESOURCE,
                user={"sub": sub, "email": f"{sub}@example.test"},
            )
        rows = signed_in.get("/api/oauth/grants").json()["grants"]
        assert sorted(g["subject"] for g in rows) == ["op-1", "op-2"]
        gone = signed_in.delete(
            f"/api/oauth/grants/{registered['client_id']}", params={"subject": "op-1"}
        )
        assert gone.json()["revoked"] == 2  # its access and refresh token
        rows = signed_in.get("/api/oauth/grants").json()["grants"]
        assert [g["subject"] for g in rows] == ["op-2"]

    @pytest.mark.parametrize(
        "verifier,challenge_value",
        [("é" * 43, "a" * 43), ("a" * 43, "é" * 43), ("a" * 43, "short")],
    )
    def test_pkce_refuses_rather_than_raising(self, verifier, challenge_value):
        assert oauth.pkce_matches(verifier, challenge_value) is False

    def test_an_authorization_with_a_malformed_challenge_is_refused(self, signed_in):
        registered = register(signed_in)
        params = authorize_params(registered["client_id"], "é" * 43)
        response = signed_in.get("/oauth/authorize", params=params)
        assert response.status_code == 302
        assert "error=invalid_request" in response.headers["location"]

    def test_an_mcp_client_cannot_manage_grants(self, signed_in):
        _registered, tokens = full_flow(signed_in)
        signed_in.cookies.clear()
        response = signed_in.get(
            "/api/oauth/grants",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert response.status_code == 401


# ── Client ID Metadata Documents ─────────────────────────────────────────────


class TestMetadataDocuments:
    CLIENT = "https://client.example/oauth/metadata.json"

    def _document(self, **override):
        return {
            "client_id": self.CLIENT,
            "client_name": "Metadata Client",
            "redirect_uris": [REDIRECT],
            "token_endpoint_auth_method": "none",
            **override,
        }

    def _serve(self, monkeypatch, response: httpx.Response):
        real = httpx.AsyncClient

        def factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(lambda request: response)
            return real(*args, **kwargs)

        monkeypatch.setattr(oauth.httpx, "AsyncClient", factory)

    def test_a_metadata_document_client_completes_the_flow(
        self, signed_in, monkeypatch
    ):
        self._serve(monkeypatch, httpx.Response(200, json=self._document()))
        verifier, challenge = pkce()
        answer = code_from(consent(signed_in, authorize_params(self.CLIENT, challenge)))
        tokens = signed_in.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": answer["code"],
                "redirect_uri": REDIRECT,
                "client_id": self.CLIENT,
                "code_verifier": verifier,
            },
        )
        assert tokens.status_code == 200
        assert mcp(signed_in, tokens.json()["access_token"]).status_code == 200

    def test_the_page_names_who_vouches_and_warns_of_a_localhost_redirect(
        self, signed_in, monkeypatch
    ):
        self._serve(monkeypatch, httpx.Response(200, json=self._document()))
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize", params=authorize_params(self.CLIENT, challenge)
        )
        assert "Identified by <code>client.example</code>" in page.text
        assert "returns to this computer" in page.text

    def test_a_registered_client_gets_no_such_warning(self, signed_in):
        registered = register(signed_in)
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        assert "returns to this computer" not in page.text

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(404),
            httpx.Response(200, content=b"not json"),
            httpx.Response(200, json=[1]),
            httpx.Response(200, json={"client_id": "https://other.example/x"}),
            httpx.Response(200, json={"client_id": CLIENT}),
            httpx.Response(
                200, json={"client_id": CLIENT, "redirect_uris": ["http://evil/"]}
            ),
            httpx.Response(
                200,
                json={
                    "client_id": CLIENT,
                    "redirect_uris": [REDIRECT],
                    "token_endpoint_auth_method": "client_secret_post",
                },
            ),
            httpx.Response(200, content=b"{" + b" " * (70 * 1024) + b"}"),
        ],
    )
    def test_a_bad_document_is_refused_on_the_page(
        self, signed_in, monkeypatch, response
    ):
        self._serve(monkeypatch, response)
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize", params=authorize_params(self.CLIENT, challenge)
        )
        assert page.status_code == 400
        assert "location" not in page.headers

    @pytest.mark.parametrize(
        "client_id",
        [
            "https://127.0.0.1/meta.json",
            "https://10.0.0.5/meta.json",
            "https://localhost/meta.json",
            "https://[::1]/meta.json",
        ],
    )
    def test_a_private_address_is_never_fetched(
        self, signed_in, monkeypatch, client_id
    ):
        def explode(*_a, **_k):
            raise AssertionError("fetched")

        monkeypatch.setattr(oauth.httpx, "AsyncClient", explode)
        _verifier, challenge = pkce()
        page = signed_in.get(
            "/oauth/authorize", params=authorize_params(client_id, challenge)
        )
        assert page.status_code == 400

    def test_a_document_is_fetched_only_for_a_signed_in_operator(
        self, app_client, monkeypatch
    ):
        def explode(*_a, **_k):
            raise AssertionError("fetched before sign-in")

        monkeypatch.setattr(oauth.httpx, "AsyncClient", explode)
        _verifier, challenge = pkce()
        response = app_client.get(
            "/oauth/authorize", params=authorize_params(self.CLIENT, challenge)
        )
        assert response.status_code == 302
        assert response.headers["location"].startswith("/auth/login")


# ── The static token and the cookie still work beside OAuth ─────────────────


class TestOnlyOAuth:
    def test_the_browsers_cookie_does_not_open_mcp(self, signed_in):
        """OAuth is the one way in; the UI reads the catalogue elsewhere."""
        response = signed_in.post("/mcp", json=TOOLS_LIST, headers=LEGACY)
        assert response.status_code == 401

    def test_nothing_static_opens_mcp(self, app_client):
        assert mcp(app_client, "s3cret").status_code == 401


class TestPkce:
    def test_matches(self):
        verifier, challenge = pkce()
        assert oauth.pkce_matches(verifier, challenge)
        assert not oauth.pkce_matches(verifier + "x", challenge)

    @pytest.mark.parametrize("length", [42, 129])
    def test_length_is_bounded(self, length):
        verifier = "a" * length
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        assert not oauth.pkce_matches(verifier, challenge)


class TestReturnPath:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("/oauth/authorize?x=1", "/oauth/authorize?x=1"),
            (None, "/"),
            ("", "/"),
            ("https://evil.example", "/"),
            ("//evil.example", "/"),
            ("/\\evil.example", "/"),
            ("/ok\r\nSet-Cookie: x", "/"),
        ],
    )
    def test_only_a_local_path(self, value, expected):
        from spark_pulse.auth import safe_return_path

        assert safe_return_path(value) == expected


# ── Pending authorisations live in the database (#286) ──────────────────────


class TestPendingAuthorisations:
    def pending_rows(self):
        from sqlalchemy import select

        from spark_pulse.db import session_scope

        with session_scope() as db:
            return list(db.execute(select(oauth_store.OAuthPending)).scalars())

    def start(self, client):
        registered = register(client)
        _verifier, challenge = pkce()
        page = client.get(
            "/oauth/authorize",
            params=authorize_params(registered["client_id"], challenge),
        )
        return page.text.split('name="request_id" value="')[1].split('"')[0]

    def test_a_request_is_a_row_holding_only_digests(self, signed_in):
        request_id = self.start(signed_in)
        (row,) = self.pending_rows()
        assert row.key_hash == oauth_store.digest(request_id)
        assert row.session_hash == oauth_store.digest(signed_in.cookies["token"])
        assert request_id not in str(row.payload)
        assert signed_in.cookies["token"] not in str(row.payload)

    def test_the_answer_may_come_from_another_process(self, signed_in):
        """Nothing about the request is held in this process: a leader change
        between the page and the answer loses nothing."""
        request_id = self.start(signed_in)
        # What a new process would have: the same database, no memory.
        answer = signed_in.post(
            "/oauth/authorize", data={"request_id": request_id, "decision": "allow"}
        )
        assert "code" in code_from(answer)
        assert self.pending_rows() == []

    def test_an_answer_is_good_once(self, signed_in):
        request_id = self.start(signed_in)
        data = {"request_id": request_id, "decision": "allow"}
        assert signed_in.post("/oauth/authorize", data=data).status_code == 302
        assert "expired" in signed_in.post("/oauth/authorize", data=data).text

    def test_another_session_cannot_answer(self, signed_in):
        request_id = self.start(signed_in)
        other = sessions.create(
            expires_at=time.time() + 3600, user={"sub": "someone-else"}
        )
        signed_in.cookies.set("token", other)
        response = signed_in.post(
            "/oauth/authorize", data={"request_id": request_id, "decision": "allow"}
        )
        assert "expired" in response.text

    def test_an_old_request_is_refused_and_swept_on_write(self, signed_in, monkeypatch):
        monkeypatch.setattr(oauth_store, "SWEEP_SECONDS", 0)
        old = self.start(signed_in)
        from sqlalchemy import update

        from spark_pulse.db import session_scope

        with session_scope() as db:
            db.execute(update(oauth_store.OAuthPending).values(expires_at=1.0))
        self.start(signed_in)  # a write: the old row goes
        assert [r.key_hash for r in self.pending_rows()] != [oauth_store.digest(old)]
        assert len(self.pending_rows()) == 1
        response = signed_in.post(
            "/oauth/authorize", data={"request_id": old, "decision": "allow"}
        )
        assert "expired" in response.text


class TestSingleUse:
    """Two replicas answering the same consent or callback: one wins."""

    @staticmethod
    def race(take, key, workers=8):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        gate = threading.Barrier(workers)

        def attempt():
            gate.wait()
            return take(key)

        with ThreadPoolExecutor(workers) as pool:
            return [f.result() for f in [pool.submit(attempt) for _ in range(workers)]]

    def test_only_one_taker_gets_a_consent_request(self):
        for round_ in range(10):
            key = f"req-{round_}"
            oauth_store.put_pending(key, "session", {"n": round_}, 600)
            got = [r for r in self.race(oauth_store.take_pending, key) if r is not None]
            assert got == [(oauth_store.digest("session"), {"n": round_})]

    def test_only_one_taker_gets_a_login(self):
        for round_ in range(10):
            state = f"state-{round_}"
            oauth_store.put_login(state, "nonce", "/x", 600)
            got = [r for r in self.race(oauth_store.take_login, state) if r is not None]
            assert got == [("nonce", "/x")]

    def test_the_fallback_without_returning_is_as_single_use(self, monkeypatch):
        """SQLite before 3.35 has no ``DELETE ... RETURNING``."""
        monkeypatch.setattr(oauth_store, "_supports_returning", lambda db: False)
        for round_ in range(5):
            key = f"fb-{round_}"
            oauth_store.put_pending(key, "session", {"n": round_}, 600)
            got = [r for r in self.race(oauth_store.take_pending, key) if r is not None]
            assert got == [(oauth_store.digest("session"), {"n": round_})]
        oauth_store.put_login("fb-state", "nonce", "/x", 600)
        assert oauth_store.take_login("fb-state") == ("nonce", "/x")
        assert oauth_store.take_login("fb-state") is None

    def test_an_expired_row_is_refused_even_before_a_sweep(self):
        oauth_store.put_login("old", "n", "", -1)
        oauth_store.put_pending("old", "s", {}, -1)
        assert oauth_store.take_login("old") is None
        assert oauth_store.take_pending("old") is None

    def test_a_full_table_refuses_the_new_row_and_keeps_every_live_one(
        self, monkeypatch
    ):
        monkeypatch.setattr(oauth_store, "MAX_PENDING", 5)
        oauth_store.put_login("legit", "nonce", "/x", 600)
        oauth_store.put_pending("legit", "session", {"n": 1}, 600)
        for i in range(4):
            oauth_store.put_login(f"flood{i}", "n", "", 600)
            oauth_store.put_pending(f"flood{i}", "s", {}, 600)
        for i in range(10):
            with pytest.raises(oauth_store.PendingFull):
                oauth_store.put_login(f"more{i}", "n", "", 600)
            with pytest.raises(oauth_store.PendingFull):
                oauth_store.put_pending(f"more{i}", "s", {}, 600)
        # The legitimate ones were never evicted.
        assert oauth_store.take_login("legit") == ("nonce", "/x")
        assert oauth_store.take_pending("legit")[1] == {"n": 1}
        # A taken row frees a slot.
        oauth_store.put_login("after", "n", "", 600)

    def test_only_expired_rows_are_dropped_to_make_room(self, monkeypatch):
        monkeypatch.setattr(oauth_store, "MAX_PENDING", 3)
        monkeypatch.setattr(oauth_store, "SWEEP_SECONDS", 3600)
        oauth_store.put_login("a", "n", "", -1)
        oauth_store.put_login("b", "n", "", -1)
        oauth_store.put_login("live", "n", "", 600)
        oauth_store.put_login("new", "n", "", 600)  # full: sweeps the expired
        assert oauth_store.take_login("live") is not None
        assert oauth_store.take_login("new") is not None

    def test_the_window_limiter_counts_per_key(self):
        from spark_pulse.rate_limit import SlidingWindow

        window = SlidingWindow(2, 10)
        assert window.hit("a", 0) is None and window.hit("a", 1) is None
        assert window.hit("a", 2) >= 1
        assert window.hit("b", 2) is None
        assert window.hit("a", 11) is None
