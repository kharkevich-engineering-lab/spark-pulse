"""The boundaries a browser can reach, and what may cross them.

Each test here corresponds to a hole the review found open, so each one names
what it would cost rather than only what it asserts.

The theme is that this control plane runs on an operator's own machine and,
with ``auth_enabled`` false by default, answers every caller. That makes the
*browser* the boundary: whatever page the operator happens to have open is the
one thing on the network that can reach ``localhost:8100`` with intent. Two
mechanisms keep it out, and both were absent:

* CORS may not reflect an arbitrary origin, or a page on another site can read
  the answers.
* A state-changing request carrying a foreign ``Origin`` must be refused, or a
  page on another site can provoke writes whether or not it can read them.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from spark_pulse import app as app_module
from spark_pulse import config as config_module
from spark_pulse.app import create_app
from spark_pulse.config import config


@pytest.fixture(autouse=True)
def private_config_files(tmp_path, monkeypatch):
    """Never write to the developer's own ``~/.config/spark-pulse``."""
    monkeypatch.setattr(config_module, "_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(config_module, "_SECRETS_PATH", tmp_path / "secrets.json")
    snapshot = dict(config._data)
    yield
    config._data.clear()
    config._data.update(snapshot)


@pytest.fixture
def client():
    with TestClient(create_app()) as test_client:
        yield test_client


# ── CORS ────────────────────────────────────────────────────────────────────


def test_a_foreign_origin_is_not_reflected_back(client):
    """The headline finding.

    Starlette reflects the caller's own ``Origin`` when the wildcard is
    combined with ``allow_credentials``, so ``allow_origins=["*"]`` did not
    mean "no credentials, no reading" — it meant every page the operator
    visits could read this API's answers.
    """
    response = client.get("/health", headers={"Origin": "https://evil.example"})

    assert response.status_code == 200
    allowed = response.headers.get("access-control-allow-origin")
    assert allowed != "https://evil.example"
    assert allowed != "*"


def test_the_uis_own_origin_is_allowed(client):
    """And the fix must not break the product it protects."""
    origin = f"http://localhost:{config.webui_port}"

    response = client.get("/health", headers={"Origin": origin})

    assert response.headers.get("access-control-allow-origin") == origin


def test_the_dev_server_origin_is_allowed(client):
    """``run-dev-server.sh`` serves the SPA from Vite and proxies /api here,
    so the browser's Origin is Vite's. Forgetting it breaks every dev run."""
    response = client.get("/health", headers={"Origin": "http://localhost:3000"})

    assert response.headers.get("access-control-allow-origin") == (
        "http://localhost:3000"
    )


def test_a_foreign_preflight_is_not_granted(client):
    response = client.options(
        "/api/settings",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "PUT",
        },
    )

    assert response.headers.get("access-control-allow-origin") is None


# ── Cross-origin writes ─────────────────────────────────────────────────────


def test_a_write_from_a_foreign_origin_is_refused(client):
    """The other half: a form post needs no CORS grant to *happen*.

    Reading the answer is blocked by CORS; performing the write is not. Only
    an origin check on the request itself stops a page on another site from
    stopping deployments in the operator's browser.
    """
    response = client.put(
        "/api/settings",
        json={"job_retention_days": 1},
        headers={"Origin": "https://evil.example"},
    )

    assert response.status_code == 403
    assert "evil.example" in response.json()["detail"]


def test_a_write_from_the_uis_own_origin_is_allowed(client):
    origin = f"http://localhost:{config.webui_port}"

    response = client.put(
        "/api/settings", json={"job_retention_days": 3}, headers={"Origin": origin}
    )

    assert response.status_code == 200


def test_a_write_with_no_origin_is_allowed(client):
    """``curl``, the MCP client and the test client are not CSRF victims.

    A browser attaches ``Origin`` to every cross-origin request and to every
    unsafe same-origin one, so "no Origin" is exactly the set of callers that
    cannot be driven by a hostile page.
    """
    response = client.put("/api/settings", json={"job_retention_days": 5})

    assert response.status_code == 200


def test_a_read_from_a_foreign_origin_is_not_itself_refused(client):
    """Safe methods are not the origin check's business — CORS is.

    Refusing them here would break nothing an attacker cares about and would
    break link previews and health probes.
    """
    response = client.get("/health", headers={"Origin": "https://evil.example"})

    assert response.status_code == 200


# ── The settings write surface ──────────────────────────────────────────────


def test_settings_cannot_turn_authentication_off(client):
    """``update`` writes straight into settings.json, and ``auth_enabled`` is
    read from settings.json. Without an allowlist the settings endpoint is the
    way past every other check in the system."""
    response = client.put("/api/settings", json={"auth_enabled": False})

    assert response.status_code == 400
    assert "auth_enabled" in response.json()["detail"]


def test_settings_cannot_write_a_secret(client):
    response = client.put("/api/settings", json={"oidc_client_secret": "stolen"})

    assert response.status_code == 400
    assert config.oidc_client_secret != "stolen"


def test_settings_still_accepts_what_it_reports(client):
    """The allowlist is the response's own field set, so a round trip works."""
    current = client.get("/api/settings").json()
    editable = {
        key: value
        for key, value in current.items()
        if key not in {"env_managed", "engines", "engine_indexes"}
    }

    response = client.put("/api/settings", json=editable)

    assert response.status_code == 200


def test_settings_json_is_not_world_readable(client, tmp_path):
    """It holds ``oidc_client_secret`` whenever OIDC is configured here."""
    client.put("/api/settings", json={"job_retention_days": 9})
    path = config_module._SETTINGS_PATH

    assert path.exists()
    assert json.loads(path.read_text())["job_retention_days"] == 9
    assert path.stat().st_mode & 0o077 == 0


# ── Unmatched API paths ─────────────────────────────────────────────────────


def test_an_unknown_api_path_is_a_404_not_the_spa(client):
    """The SPA catch-all answers every method, so a mistyped or removed
    endpoint answered with 200 and a page of HTML. A client cannot tell that
    from success, and the ones that suffer are the ones least able to
    complain: an MCP tool call or a script parsing HTML as though it were the
    JSON it asked for."""
    for method, path in (
        ("post", "/api/deployment"),  # the real one is /api/deployments
        ("delete", "/api/nodes"),
        ("get", "/api/no-such-thing"),
        ("post", "/auth/nope"),
    ):
        response = getattr(client, method)(path)
        assert response.status_code == 404, f"{method.upper()} {path}"
        assert response.headers["content-type"].startswith("application/json")


def test_a_client_side_route_still_gets_the_app(client, tmp_path, monkeypatch):
    """And the catch-all still does the job it exists for.

    The UI directory is stood up here rather than assumed. It is build output:
    present on a developer's machine that has run the frontend build, absent
    in the CI job that runs these tests, so a test that just asks for a route
    asserts "the frontend happens to be built" in one place and raises in the
    other.
    """
    index = tmp_path / "index.html"
    index.write_text("<!doctype html><title>Spark Pulse</title>")
    monkeypatch.setattr(app_module, "_UI_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_INDEX_FILE", index)

    response = client.get("/monitoring")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")


def test_a_nested_route_is_the_spa_and_a_missing_asset_is_a_404(
    client, monkeypatch, tmp_path
):
    """A pasted /cluster/<id> loaded a blank page: the bundle was asked for
    relative to it, and the server answered the missing script with
    index.html, which a module script refuses. The route still gets the page;
    a build asset that is not there is an honest 404 rather than HTML."""
    index = tmp_path / "index.html"
    index.write_text("<!doctype html><title>Spark Pulse</title>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "index-abc.js").write_text("export {};")
    monkeypatch.setattr(app_module, "_UI_DIR", tmp_path)
    monkeypatch.setattr(app_module, "_INDEX_FILE", index)

    page = client.get("/cluster/c0ntr01plane00000000000000000001")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")

    bundle = client.get("/assets/index-abc.js")
    assert bundle.status_code == 200
    assert "javascript" in bundle.headers["content-type"]

    assert client.get("/assets/index-gone.js").status_code == 404


def test_a_build_asset_name_cannot_ask_about_files_outside_the_build(
    client, monkeypatch, tmp_path
):
    """A name that climbs out of the UI directory is a missing asset like any
    other: it is answered the same whether or not a file is there."""
    ui = tmp_path / "ui"
    (ui / "assets").mkdir(parents=True)
    index = ui / "index.html"
    index.write_text("<!doctype html><title>Spark Pulse</title>")
    (tmp_path / "outside.txt").write_text("not part of the build")
    monkeypatch.setattr(app_module, "_UI_DIR", ui)
    monkeypatch.setattr(app_module, "_INDEX_FILE", index)

    there = client.get("/assets/%2e%2e/%2e%2e/outside.txt")
    gone = client.get("/assets/%2e%2e/%2e%2e/nothing-here.txt")

    assert there.status_code == gone.status_code == 404
    assert there.json() == {"detail": "Not Found: /assets/../../outside.txt"}


# ── The MCP endpoint's own credential ───────────────────────────────────────


def test_mcp_is_open_when_no_token_is_configured(client):
    """Unset keeps the previous behaviour exactly: the session governs."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    response = client.post("/mcp", json=body)

    assert response.status_code == 200
    assert "result" in response.json()


def test_mcp_asks_for_nothing_while_auth_is_off():
    """With auth off the operator's browser is the boundary for the whole API,
    and /mcp is part of it."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(create_app()) as client:
        response = client.post("/mcp", json=body)
        assert response.status_code == 200
        assert "result" in response.json()


def test_mcp_requires_an_oauth_token_while_auth_is_on(monkeypatch):
    """With auth on, /mcp takes an OAuth access token issued for it and
    nothing else, and its absence is a 401 naming where to get one
    (test_oauth.py walks the flow)."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    app = create_app()
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    with TestClient(app) as guarded:
        refused = guarded.post("/mcp", json=body)
        assert refused.status_code == 401
        assert "resource_metadata=" in refused.headers["www-authenticate"]
        assert (
            guarded.post(
                "/mcp", json=body, headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )


# ── Joining without SSH (#282) ───────────────────────────────────────────────


def test_only_the_binary_and_the_bundle_are_public_under_agent(monkeypatch):
    """With auth on, two paths under ``/agent/`` answer without a session and
    nothing else does; the routes that mint, admit or deny need one."""
    app = create_app()
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    with TestClient(app) as guarded:
        assert guarded.get("/agent/bin?platform=plan9").status_code == 400
        assert guarded.get("/agent/install.sh").status_code == 401
        # Plain GET with no Accept header, as curl sends it.
        assert guarded.get("/agent/bundle?platform=plan9").status_code == 400
        for path in ("/agent/", "/agent/token", "/agent/bin/x", "/agent/other"):
            assert guarded.get(path).status_code == 401, path
        for path in (
            "/api/nodes/join-tokens",
            "/api/nodes/abc/admit",
            "/api/nodes/abc/deny",
        ):
            assert guarded.post(path, json={}).status_code == 401, path


def test_a_minted_token_is_in_the_one_response_and_nowhere_else_on_the_web_port(
    monkeypatch,
):
    """The token is returned once, to the operator who minted it. It is in no
    URL, no header and no other body the web port serves."""
    import asyncio
    import tempfile
    from pathlib import Path

    from spark_pulse.agent import join as agent_join

    monkeypatch.setattr(
        agent_join, "bundle_hashes", lambda: {"aarch64-unknown-linux-musl": "ab" * 32}
    )
    monkeypatch.setattr(
        agent_join, "binary_hashes", lambda: {"aarch64-unknown-linux-musl": "cd" * 32}
    )

    import httpx

    from spark_pulse.agent import identity as ident
    from spark_pulse.agent import runtime as agent_runtime
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.runtime import ControlPlaneRuntime
    from spark_pulse.agent.server import ControlPlaneServer
    from spark_pulse.mock import node_registry as mock_registry

    async def scenario():
        directory = Path(tempfile.mkdtemp())
        ca = ident.CertificateAuthority.load_or_create(directory / "ca")
        server = ControlPlaneServer(
            ca=ca,
            directory=directory,
            host="127.0.0.1",
            session_port=0,
            enrollment_port=0,
            ip_addresses=["10.9.8.7"],
            hub=AgentHub(cluster_id=ca.cluster_id, epoch=1),
        )
        await server.start()
        mock_registry.reset()
        mock_registry.update_node(
            "c0ntr01plane00000000000000000001", address="10.9.8.7"
        )
        try:
            runtime = ControlPlaneRuntime(server, asyncio.get_running_loop())
            with agent_runtime.use(runtime):
                transport = httpx.ASGITransport(app=create_app())
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://test"
                ) as web:
                    minted = await web.post(
                        "/api/nodes/join-tokens",
                        json={"name": "lab", "ttl_seconds": 600},
                    )
                    token = minted.json()["token"]
                    secret = token.rsplit(".", 1)[1]
                    seen = [
                        await web.get("/api/nodes"),
                        await web.get("/agent/bundle?platform=plan9"),
                        await web.get("/api/config"),
                    ]
                    for response in seen:
                        assert secret not in response.text
                        assert secret not in str(response.headers)
                        assert secret not in str(response.url)
                    command = minted.json()["command"]
                    # Not in the command at all (the agent asks for it); the URL the
                    # binary is fetched from carries no token.
                    assert secret not in command
                    fetched = command.split("curl -fsSL ")[1].split(" ")[0]
                    # The URL the binary is fetched from names the platform and
                    # nothing else: no token in it.
                    assert secret not in fetched and "token" not in fetched
        finally:
            await server.stop(grace=0)
            mock_registry.reset()

    asyncio.run(scenario())


# ── Replicas (#285) ─────────────────────────────────────────────────────────


@pytest.fixture
def replicas(tmp_path, monkeypatch):
    """A leader and a standby of the real app, joined in process."""
    from standby_fixtures import standby_of

    from spark_pulse import cluster

    # Only the key, not HA mode: these apps are real but run without a lease.
    monkeypatch.setattr(cluster, "cluster_key", lambda: b"k" * 32)
    leader_app = create_app()
    standby_app, http = standby_of(leader_app)
    reached = []
    inner = http._transport

    original = inner.handle_async_request

    async def counted(request):
        reached.append(request)
        return await original(request)

    inner.handle_async_request = counted
    with TestClient(leader_app) as leader, TestClient(standby_app) as standby:
        yield leader, standby, reached


def test_a_foreign_origin_is_refused_through_a_standby(replicas):
    """The standby refuses it itself: the leader is never asked."""
    _leader, standby, reached = replicas
    response = standby.post(
        "/api/settings", json={}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403
    assert reached == []


def test_a_same_origin_write_is_proxied_and_the_leader_accepts_it(replicas):
    """The client's own Host and Origin reach the leader, whose CSRF check
    therefore sees what it would have seen had the request come to it."""
    _leader, standby, reached = replicas
    response = standby.post(
        "/api/mcp/tools",
        json={},
        headers={"Origin": "http://testserver"},
    )
    assert len(reached) == 1
    assert response.status_code != 403
    assert reached[0].headers["origin"] == "http://testserver"
    assert reached[0].headers["host"] == "testserver"


def test_a_standby_answers_like_the_leader(replicas):
    leader, standby, _reached = replicas
    for path in ("/api/config", "/api/mcp/tools", "/api/nope"):
        a, b = leader.get(path), standby.get(path)
        assert (a.status_code, a.json()) == (b.status_code, b.json()), path


def test_a_proxy_header_from_outside_is_refused(replicas):
    """Nobody but a replica can claim to be one, on either kind of replica."""
    leader, standby, _reached = replicas
    for client in (leader, standby):
        forged = client.get(
            "/api/config", headers={"X-Spark-Pulse-Proxy": "v1.1.abc.deadbeef"}
        )
        assert forged.status_code == 403
    from spark_pulse import leader_proxy

    header = leader_proxy.sign(
        "GET",
        "/api/config",
        b"",
        audience=leader_proxy.audience_of("leader:2:bb", 3),
    )
    assert (
        leader.get("/api/config", headers={"X-Spark-Pulse-Proxy": header}).status_code
        == 200
    )
    # The same header again is a replay.
    assert (
        leader.get("/api/config", headers={"X-Spark-Pulse-Proxy": header}).status_code
        == 403
    )


def test_a_standby_serves_health_itself(replicas):
    _leader, standby, reached = replicas
    assert standby.get("/health").status_code == 200
    assert reached == []


# ── The helper's consequential tunings (#308) ───────────────────────────────


@pytest.mark.asyncio
async def test_a_consequential_tuning_never_rides_the_helper_with_sign_in_off(
    request,
    agent_server,
    agent_fleet,
    agent_bundle,
    tmp_path,
    helper_fleet,
    monkeypatch,
):
    """With ``auth_enabled`` false the API answers every caller, so a POST that
    names the desktop (or snapd) must not reach the helper's
    ``SetConsequentialTuning``: nobody has been asked, and the helper acts as
    root. The plain class still may. Through the real route and the real treat."""
    import asyncio

    import httpx

    from spark_pulse.agent import doctor
    from spark_pulse.agent import runtime as agent_runtime
    from spark_pulse.agent.runtime import ControlPlaneRuntime
    from spark_pulse.mock import node_registry as mock_registry
    from spark_pulse.mock import profiles
    from tests.agent_bootstrap_fixtures import make_node
    from tests.test_agent_doctor import install
    from tests.test_router_nodes_install import PEER_ID

    node = make_node(tmp_path, profile=profiles.SPARK_WITH_HELPER)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    mock_registry.reset()
    request.addfinalizer(mock_registry.reset)
    real = doctor.treat

    async def onto_the_enrolled_node(server, node_id, **kwargs):
        kwargs["access"] = None
        return await real(server, report.node_id, **kwargs)

    monkeypatch.setattr(doctor, "treat", onto_the_enrolled_node)
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    transport = httpx.ASGITransport(app=create_app())
    with agent_runtime.use(runtime):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            assert config.auth_enabled is False
            answer = await c.post(
                f"/api/nodes/{PEER_ID}/doctor",
                json={"apply": ["desktop", "snapd", "bluetooth"]},
            )
    assert answer.status_code == 200, answer.text
    repairs = {r["check"]: r for r in answer.json()["repairs"]}
    for check in ("tuning-desktop", "tuning-snapd"):
        assert repairs[check]["applied"] is False
        assert "run these on that machine" in repairs[check]["detail"]
    assert node.default_target == "graphical.target"
    assert node.system_units["gdm3.service"].active
    assert node.system_units["snapd.service"].active
    calls = [c[1] for c in helper_fleet.service.helper_calls]
    assert "set_consequential_tuning" not in calls
    # The plain class is the helper's whenever it is running.
    assert repairs["tuning-bluetooth"]["applied"] is True
    assert repairs["tuning-bluetooth"]["via"] == "helper"
