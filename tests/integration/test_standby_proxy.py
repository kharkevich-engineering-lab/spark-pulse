"""Two replicas on one PostgreSQL: the proxy and the state that outlives a leader (#285, #286).

Both control planes are the real app, one process each in spirit: two
``Leadership`` objects take and lose the real lease row, the standby's proxy
dials the leader through an in-process transport, and the OAuth, login and MCP
task state is written by one replica and read by the other.
"""

from __future__ import annotations

import time

import httpx
import pytest
from sqlalchemy import update

from spark_pulse import db, leader_proxy, mcp_tasks, oauth_store
from spark_pulse.app import create_app
from spark_pulse.leader_proxy import LeaderProxy, ProxySignature
from spark_pulse.tools import leadership
from spark_pulse.tools.leadership import ControlLease, Leadership


def lease(holder: str, url: str) -> Leadership:
    return Leadership(holder=holder, url=url, ha=True, background_gain=False)


def expire() -> None:
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(expires_at=0.0))


def build(own: Leadership, other_app=None):
    """A replica's app, its proxy told which lease it answers to."""
    app = create_app()
    http = None
    if other_app is not None:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app),
            base_url="http://leader.example",
        )
    for entry in app.user_middleware:
        if entry.cls is LeaderProxy:
            entry.kwargs.update(lease=lambda: own, client=lambda: http)
        elif entry.cls is ProxySignature:
            entry.kwargs.update(lease=lambda: own)
    return app


@pytest.fixture
def pair(ha_env):
    a, b = lease("a:1:aa", "http://leader.example"), lease("b:2:bb", "http://b.example")
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()
    leadership.install(a)
    leader_app = build(a)
    standby_app = build(b, leader_app)
    yield a, b, leader_app, standby_app
    leadership.uninstall(a)


def web(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://spark.test"
    )


async def test_a_standby_answers_like_the_leader_on_the_real_lease(pair):
    _a, _b, leader_app, standby_app = pair
    async with web(leader_app) as leader, web(standby_app) as standby:
        for path in ("/api/config", "/api/mcp/tools", "/api/nope"):
            one, two = await leader.get(path), await standby.get(path)
            assert (one.status_code, one.json()) == (two.status_code, two.json()), path
        assert (await standby.get("/health")).json()["role"] in ("leader", "standby")


async def test_a_signed_request_is_good_once_on_the_leader(pair):
    a, _b, leader_app, _standby = pair
    audience = leader_proxy.audience_of(a.holder, a.term)
    header = leader_proxy.sign("GET", "/api/config", b"", audience=audience)
    # Signed for another leader, the same header is refused.
    other = leader_proxy.sign("GET", "/api/config", b"", audience="x|1")
    async with web(leader_app) as leader:
        sent = {leader_proxy.PROXY_HEADER: header}
        assert (await leader.get("/api/config", headers=sent)).status_code == 200
        assert (await leader.get("/api/config", headers=sent)).status_code == 403
        wrong = {leader_proxy.PROXY_HEADER: other}
        assert (await leader.get("/api/config", headers=wrong)).status_code == 403
        forged = {leader_proxy.PROXY_HEADER: "v1.1.n.00"}
        assert (await leader.get("/api/config", headers=forged)).status_code == 403


def test_a_consent_request_outlives_the_leader_that_started_it(ha_env):
    first = lease("a:1:aa", "http://a.example")
    first.tick()
    oauth_store.put_pending("req-1", "session-token", {"client_id": "c"}, 600)
    expire()
    second = lease("b:2:bb", "http://b.example")
    second.tick()
    assert second.is_leader() and second.term == 2
    session_hash, payload = oauth_store.take_pending("req-1")
    assert session_hash == oauth_store.digest("session-token")
    assert payload == {"client_id": "c"}
    assert oauth_store.take_pending("req-1") is None


def test_a_login_outlives_the_leader_that_started_it(ha_env):
    first = lease("a:1:aa", "http://a.example")
    first.tick()
    oauth_store.put_login("state-1", "nonce-1", "/oauth/authorize?x=1", 600)
    expire()
    second = lease("b:2:bb", "http://b.example")
    second.tick()
    assert oauth_store.take_login("state-1") == ("nonce-1", "/oauth/authorize?x=1")
    assert oauth_store.take_login("state-1") is None


def test_an_expired_pending_row_is_swept_by_the_next_write(ha_env, monkeypatch):
    monkeypatch.setattr(oauth_store, "SWEEP_SECONDS", 0)
    oauth_store.put_pending("old", "s", {}, ttl=-1)
    oauth_store.put_login("old-state", "n", "", ttl=-1)
    oauth_store.put_pending("new", "s", {}, 600)
    oauth_store.put_login("new-state", "n", "", 600)
    assert oauth_store.take_pending("old") is None
    assert oauth_store.take_login("old-state") is None
    assert oauth_store.take_pending("new") is not None


def test_a_task_the_old_leader_left_working_ends_when_the_new_one_takes_over(ha_env):
    first = lease("a:1:aa", "http://a.example")
    first.tick()
    leadership.install(first)
    try:
        record = mcp_tasks.TaskRecord(task_id="t-1", subject="s", term=first.term)
        mcp_tasks._insert(record)
        mcp_tasks._insert(
            mcp_tasks.TaskRecord(task_id="t-2", subject="s", status="completed", term=1)
        )
    finally:
        leadership.uninstall(first)
    expire()
    second = lease("b:2:bb", "http://b.example")
    second.tick()
    assert second.term == 2
    assert mcp_tasks.fail_stale(second.term) == 1
    ended = mcp_tasks.load("t-1", "s")
    assert ended.status == "failed" and mcp_tasks.RESTARTED in ended.error["message"]
    assert mcp_tasks.load("t-2", "s").status == "completed"
    # A late write from the deposed follower does not reopen it.
    record.status = "completed"
    assert mcp_tasks._save(record) is False


def test_a_finished_task_is_swept_after_its_time_to_live(ha_env):
    old = mcp_tasks.TaskRecord(task_id="old", subject="s", status="completed")
    old.finished = time.time() - mcp_tasks.TTL_MS / 1000 - 1
    mcp_tasks._insert(old)
    assert mcp_tasks.load("old", "s") is None
