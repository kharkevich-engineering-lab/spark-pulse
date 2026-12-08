"""A standby proxies the stateful surface to the leader, signed (#285).

Two ASGI stacks stand in for two replicas: a leader (the signature check and
an echo app) and a standby (the proxy over a local app), joined by an httpx
transport. Nothing here needs a PostgreSQL server or a socket.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from spark_pulse import cluster, leader_proxy
from spark_pulse.leader_proxy import (
    LeaderProxy,
    NonceCache,
    ProxyRefused,
    ProxySignature,
    sign,
    verify,
)

KEY = b"k" * 32


@pytest.fixture(autouse=True)
def cluster_key(tmp_path, monkeypatch):
    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    leader_proxy._NONCES.clear()


# ── The signature ────────────────────────────────────────────────────────────


class TestSignature:
    def signed(self, **kw):
        args = dict(method="POST", target="/api/x?a=1", body=b'{"a":1}')
        args.update(kw)
        return sign(args["method"], args["target"], args["body"], key=KEY, now=1000)

    def check(
        self,
        header,
        *,
        method="POST",
        target="/api/x?a=1",
        body=b'{"a":1}',
        now=1000.0,
        key=KEY,
    ):
        verify(header, method, target, body, key=key, now=now, nonces=NonceCache())

    def test_a_signed_request_verifies(self):
        self.check(self.signed())

    @pytest.mark.parametrize(
        "change",
        [
            {"method": "DELETE"},
            {"target": "/api/y?a=1"},
            {"target": "/api/x?a=2"},
            {"body": b'{"a":2}'},
            {"key": b"z" * 32},
        ],
    )
    def test_any_changed_part_is_refused(self, change):
        with pytest.raises(ProxyRefused, match="bad proxy signature"):
            self.check(self.signed(), **change)

    def test_a_stale_or_future_stamp_is_refused(self):
        header = self.signed()
        with pytest.raises(ProxyRefused, match="stale"):
            self.check(header, now=1000 + leader_proxy.SKEW_SECONDS + 1)
        with pytest.raises(ProxyRefused, match="stale"):
            self.check(header, now=1000 - leader_proxy.SKEW_SECONDS - 1)
        self.check(header, now=1000 + leader_proxy.SKEW_SECONDS)

    def test_a_nonce_is_good_once(self):
        header = self.signed()
        nonces = NonceCache()
        verify(
            header, "POST", "/api/x?a=1", b'{"a":1}', key=KEY, now=1000, nonces=nonces
        )
        with pytest.raises(ProxyRefused, match="replayed"):
            verify(
                header,
                "POST",
                "/api/x?a=1",
                b'{"a":1}',
                key=KEY,
                now=1001,
                nonces=nonces,
            )

    def test_a_bad_signature_does_not_spend_the_nonce(self):
        """Or anybody could burn the nonces of requests they cannot see."""
        header = self.signed()
        nonces = NonceCache()
        with pytest.raises(ProxyRefused):
            verify(header, "POST", "/api/other", b"", key=KEY, now=1000, nonces=nonces)
        verify(
            header, "POST", "/api/x?a=1", b'{"a":1}', key=KEY, now=1000, nonces=nonces
        )

    @pytest.mark.parametrize("header", ["", "v1", "v2.1.2.3", "v1.x.n.m", "v1.1000.n"])
    def test_a_malformed_header_is_refused(self, header):
        with pytest.raises(ProxyRefused, match="malformed"):
            self.check(header)

    def test_the_nonce_cache_forgets_after_its_lifetime(self):
        nonces = NonceCache(lifetime=10)
        assert nonces.first_use("n", 0)
        assert not nonces.first_use("n", 5)
        assert nonces.first_use("n", 11)

    def test_the_key_is_a_subkey_of_the_cluster_key(self):
        header = sign("GET", "/api/a", b"", now=1000)
        verify(header, "GET", "/api/a", b"", now=1000, nonces=NonceCache())
        assert cluster.subkey("proxy-mac") != cluster.cluster_key()


# ── Two stacks ───────────────────────────────────────────────────────────────


async def echo(scope, receive, send):
    """The leader's application: says what it was asked."""
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    path = scope["path"]
    if path == "/api/stream":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for i in range(3):
            await send(
                {
                    "type": "http.response.body",
                    "body": f"data: {i}\n\n".encode(),
                    "more_body": True,
                }
            )
        await send({"type": "http.response.body", "body": b""})
        return
    if path == "/api/missing":
        payload, status = {"detail": "Not Found"}, 404
    else:
        payload, status = {
            "who": "leader",
            "method": scope["method"],
            "path": path,
            "query": scope["query_string"].decode(),
            "body": body.decode(),
            "headers": {k.decode(): v.decode() for k, v in scope["headers"]},
            "via_replica": bool(scope.get("state", {}).get("via_replica")),
        }, 200
    data = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(data)).encode()),
                (b"set-cookie", b"a=1; Path=/"),
                (b"set-cookie", b"b=2; Path=/"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": data})


async def local(scope, receive, send):
    data = json.dumps({"who": "standby", "path": scope["path"]}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": data})


class Lease:
    ha = True

    def __init__(
        self, *, leader=False, url="https://leader.example", holder="other", me="me"
    ):
        self._leader = leader
        self.holder = me
        self.term = 7
        self._hint = {"leader": url, "holder": holder, "term": 7}

    def is_leader(self):
        return self._leader

    def leader_hint(self):
        return self._hint


class _LeaderSide:
    """The lease of the replica the standby's hint names (``Lease`` below)."""

    ha = True
    holder = "other"
    term = 7

    def is_leader(self):
        return True


LEADER = _LeaderSide()


def client_to(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app))


def standby(lease=None, upstream=None):
    upstream = upstream or ProxySignature(echo, lease=lambda: LEADER)
    http = client_to(upstream)
    return LeaderProxy(local, client=lambda: http, lease=lambda: lease or Lease())


async def asgi(app, method, path, *, headers=None, body=b"", query=b""):
    sent = []
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        await asyncio.sleep(3600)

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
        "client": ("203.0.113.9", 5000),
        "scheme": "https",
        "state": {},
    }
    await app(scope, receive, send)
    start = sent[0]
    out = b"".join(m.get("body", b"") for m in sent[1:])
    return start["status"], start["headers"], out


async def body_of(app, *a, **kw):
    status, headers, out = await asgi(app, *a, **kw)
    return status, headers, json.loads(out)


class TestStandby:
    async def test_the_stateful_surface_goes_to_the_leader(self):
        for path in (
            "/api/anything",
            "/sse/events",
            "/mcp",
            "/oauth/authorize",
            "/auth/login",
            "/agent/download",
        ):
            status, _, body = await body_of(standby(), "GET", path)
            assert (status, body["who"], body["path"]) == (200, "leader", path)

    async def test_what_needs_no_hub_is_served_locally(self):
        for path in (
            "/health",
            "/version",
            "/assets/app.js",
            "/.well-known/oauth-authorization-server",
            "/",
            "/runs",
            "/apix",
        ):
            _, _, body = await body_of(standby(), "GET", path)
            assert body["who"] == "standby", path

    async def test_the_leader_sees_a_signed_request_with_the_clients_own_headers(self):
        _, _, body = await body_of(
            standby(),
            "POST",
            "/api/deployments",
            headers={
                "Host": "spark.example",
                "Origin": "https://spark.example",
                "Cookie": "token=abc",
                "Authorization": "Bearer t",
                "X-Forwarded-For": "6.6.6.6",
                "X-Spark-Pulse-Internal": "forged",
            },
            body=b'{"a":1}',
            query=b"x=1&y=2",
        )
        seen = body["headers"]
        assert body["via_replica"] is True
        assert body["body"] == '{"a":1}' and body["query"] == "x=1&y=2"
        assert seen["host"] == "spark.example"
        assert seen["origin"] == "https://spark.example"
        assert seen["cookie"] == "token=abc" and seen["authorization"] == "Bearer t"
        assert seen["x-forwarded-for"] == "203.0.113.9"
        assert "x-spark-pulse-internal" not in seen
        assert seen[leader_proxy.PROXY_HEADER].startswith("v1.")

    async def test_the_answer_is_the_leaders_answer(self):
        direct = ProxySignature(echo)
        status, headers, _ = await asgi(standby(), "GET", "/api/missing")
        assert status == 404
        _, headers, _ = await asgi(standby(), "GET", "/api/x")
        assert [v for k, v in headers if k == b"set-cookie"] == [
            b"a=1; Path=/",
            b"b=2; Path=/",
        ]
        assert direct is not None

    async def test_a_leader_never_proxies(self):
        app = LeaderProxy(echo, client=lambda: None, lease=lambda: Lease(leader=True))
        _, _, body = await body_of(app, "GET", "/api/x")
        assert body["who"] == "leader"

    async def test_without_a_lease_or_outside_ha_nothing_is_proxied(self):
        for lease in (
            None,
            type("L", (), {"ha": False, "is_leader": lambda s: False})(),
        ):
            app = LeaderProxy(
                local, client=lambda: None, lease=lambda lease=lease: lease
            )
            _, _, body = await body_of(app, "GET", "/api/x")
            assert body["who"] == "standby"

    async def test_an_unknown_leader_is_a_503_with_retry_after(self):
        app = standby(Lease(url=""))
        status, headers, _ = await asgi(app, "GET", "/api/x")
        assert status == 503
        assert dict(headers)[b"retry-after"] == b"3"

    async def test_a_leader_that_is_this_process_is_not_dialled(self):
        app = standby(Lease(holder="me", me="me"))
        status, _, _ = await asgi(app, "GET", "/api/x")
        assert status == 503

    async def test_a_leader_that_cannot_be_reached_is_a_502(self):
        def refuse(request):
            raise httpx.ConnectError("down")

        http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        status, headers, out = await asgi(app, "GET", "/api/x")
        assert status == 502 and json.loads(out)["leader"] == "https://leader.example"

    async def test_a_signed_request_is_never_proxied_again(self):
        """Two replicas that disagree about who leads must not bounce it."""
        header = sign("GET", "/api/x", b"")
        _, _, body = await body_of(
            standby(), "GET", "/api/x", headers={leader_proxy.PROXY_HEADER: header}
        )
        assert body["who"] == "standby"

    async def test_an_oversized_body_is_refused(self, monkeypatch):
        monkeypatch.setattr(leader_proxy, "MAX_BODY_BYTES", 4)
        status, _, _ = await asgi(standby(), "POST", "/api/x", body=b"12345")
        assert status == 413


class TestLeaderRefusals:
    async def test_a_forged_header_is_refused(self):
        app = ProxySignature(echo)
        status, _, out = await asgi(
            app, "GET", "/api/x", headers={leader_proxy.PROXY_HEADER: "v1.1.n.deadbeef"}
        )
        assert status == 403

    async def test_a_replayed_header_is_refused(self):
        app = ProxySignature(echo)
        headers = {leader_proxy.PROXY_HEADER: sign("POST", "/api/x", b"a")}
        assert (await asgi(app, "POST", "/api/x", headers=headers, body=b"a"))[0] == 200
        assert (await asgi(app, "POST", "/api/x", headers=headers, body=b"a"))[0] == 403

    async def test_a_header_cannot_carry_another_body_or_path(self):
        app = ProxySignature(echo)
        headers = {leader_proxy.PROXY_HEADER: sign("POST", "/api/x", b"a")}
        assert (await asgi(app, "POST", "/api/x", headers=headers, body=b"b"))[0] == 403
        headers = {leader_proxy.PROXY_HEADER: sign("POST", "/api/x", b"a")}
        assert (await asgi(app, "POST", "/api/y", headers=headers, body=b"a"))[0] == 403

    async def test_a_stale_header_is_refused(self):
        app = ProxySignature(echo)
        old = sign("GET", "/api/x", b"", now=1.0)
        assert (
            await asgi(app, "GET", "/api/x", headers={leader_proxy.PROXY_HEADER: old})
        )[0] == 403

    async def test_a_request_without_the_header_is_untouched(self):
        status, _, body = await body_of(
            ProxySignature(echo), "POST", "/api/x", body=b"hi"
        )
        assert status == 200 and body["body"] == "hi" and body["via_replica"] is False

    async def test_a_control_plane_with_no_cluster_key_accepts_no_proxied_request(
        self, monkeypatch
    ):
        monkeypatch.delenv(cluster.CLUSTER_KEY_FILE_ENV)
        status, _, _ = await asgi(
            ProxySignature(echo),
            "GET",
            "/api/x",
            headers={leader_proxy.PROXY_HEADER: "v1.1.n.m"},
        )
        assert status == 403


class TestStreaming:
    async def test_a_stream_arrives_chunk_by_chunk_and_through_the_proxy(self):
        status, _, out = await asgi(standby(), "GET", "/api/stream")
        assert status == 200
        assert out == b"data: 0\n\ndata: 1\n\ndata: 2\n\n"

    async def test_the_first_chunk_is_delivered_before_the_stream_ends(self):
        release = asyncio.Event()

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: first\n\n"
                await release.wait()
                yield b"data: last\n\n"

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=Slow()
                )
            )
        )
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        got: asyncio.Queue = asyncio.Queue()
        messages = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if messages:
                return messages.pop(0)
            await asyncio.sleep(3600)

        async def send(message):
            await got.put(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/sse/events",
            "raw_path": b"/sse/events",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "state": {},
        }
        task = asyncio.ensure_future(app(scope, receive, send))
        start = await asyncio.wait_for(got.get(), 5)
        first = await asyncio.wait_for(got.get(), 5)
        assert start["status"] == 200
        assert first["body"] == b"data: first\n\n" and not task.done()
        release.set()
        rest = [await asyncio.wait_for(got.get(), 5) for _ in range(2)]
        assert rest[0]["body"] == b"data: last\n\n" and rest[1]["more_body"] is False
        await asyncio.wait_for(task, 5)

    async def test_a_client_that_leaves_closes_the_leaders_stream(self):
        closed = asyncio.Event()

        class Forever(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"data: 1\n\n"
                await asyncio.sleep(3600)

            async def aclose(self):
                closed.set()

        http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=Forever())
            )
        )
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        inbox = [{"type": "http.request", "body": b"", "more_body": False}]
        leave = asyncio.Event()

        async def receive():
            if inbox:
                return inbox.pop(0)
            await leave.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body"):
                leave.set()

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/sse/events",
            "raw_path": b"/sse/events",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "state": {},
        }
        await asyncio.wait_for(app(scope, receive, send), 5)
        assert closed.is_set()


class TestForwarding:
    """The leader acts on the scheme, host and client the standby signed."""

    @staticmethod
    async def seen_by_leader(headers=None, *, scheme="https"):
        seen = {}

        async def leader_app(scope, receive, send):
            seen["scheme"] = scope["scheme"]
            seen["client"] = scope["client"]
            seen["host"] = dict(scope["headers"]).get(b"host", b"").decode()
            await echo(scope, receive, send)

        http = client_to(ProxySignature(leader_app, lease=lambda: LEADER))
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        await asgi(app, "GET", "/api/x", headers=headers or {"Host": "spark.example"})
        return seen

    async def test_the_leader_sees_the_original_scheme_host_and_client(self):
        seen = await self.seen_by_leader()
        assert seen == {
            "scheme": "https",
            "client": ("203.0.113.9", 0),
            "host": "spark.example",
        }

    async def test_a_clients_own_forwarding_headers_are_not_passed_on(self):
        seen = await self.seen_by_leader(
            {
                "Host": "spark.example",
                "X-Forwarded-Proto": "http",
                "X-Forwarded-For": "6.6.6.6",
            }
        )
        assert seen["scheme"] == "https" and seen["client"][0] == "203.0.113.9"

    async def test_changed_forwarded_values_break_the_signature(self):
        header = sign(
            "GET", "/api/x", b"", forwarded="https\nspark.example\n203.0.113.9"
        )
        app = ProxySignature(echo)
        headers = {
            leader_proxy.PROXY_HEADER: header,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "spark.example",
            "X-Forwarded-For": "6.6.6.6",
        }
        assert (await asgi(app, "GET", "/api/x", headers=headers))[0] == 403

    async def test_a_verified_request_on_a_replica_that_is_not_the_leader_is_a_503(
        self,
    ):
        app = ProxySignature(echo, lease=lambda: Lease(leader=False))
        mine = leader_proxy.audience_of("me", 7)
        headers = {leader_proxy.PROXY_HEADER: sign("GET", "/api/x", b"", audience=mine)}
        status, response_headers, _ = await asgi(app, "GET", "/api/x", headers=headers)
        assert status == 503 and dict(response_headers)[b"retry-after"] == b"3"

    async def test_a_verified_request_on_the_leader_runs(self):
        app = ProxySignature(echo, lease=lambda: Lease(leader=True))
        mine = leader_proxy.audience_of("me", 7)
        headers = {leader_proxy.PROXY_HEADER: sign("GET", "/api/x", b"", audience=mine)}
        assert (await asgi(app, "GET", "/api/x", headers=headers))[0] == 200


class TestTimestamps:
    @pytest.mark.parametrize(
        "stamp", ["nan", "inf", "-5", "1e3", "1.5", "", "٣", "9" * 30]
    )
    def test_only_whole_positive_seconds_are_accepted(self, stamp):
        header = f"v1.{stamp}.n.00"
        with pytest.raises(ProxyRefused, match="malformed"):
            verify(header, "GET", "/api/x", b"", key=KEY, now=1000, nonces=NonceCache())


async def test_the_shared_client_is_closed_at_shutdown():
    client = leader_proxy.shared_client()
    assert leader_proxy.shared_client() is client and not client.is_closed
    await leader_proxy.close_shared_client()
    assert client.is_closed
    await leader_proxy.close_shared_client()


class TestWhatIsSigned:
    """The signature covers the bytes sent, not the bytes the client sent us."""

    async def test_a_raw_quote_in_the_query_survives_the_hop(self):
        status, _, body = await body_of(
            standby(), "GET", "/api/x", query=b'q="a b"&r=1'
        )
        assert status == 200 and body["who"] == "leader"

    async def test_dot_segments_in_the_path_survive_the_hop(self):
        status, _, body = await body_of(standby(), "GET", "/api/./x/../y")
        assert status == 200 and body["who"] == "leader"

    async def test_other_awkward_targets_survive_the_hop(self):
        for path, query in (
            ("/api/a%2Fb", b""),
            ("/api/x y", b""),
            ("/api/caf\u00e9", b"n=\xc3\xa9"),
            ("/api/x", b"a=%7B%7D&b=[1]&c=|"),
        ):
            status, _, _ = await asgi(standby(), "GET", path, query=query)
            assert status == 200, (path, query)


class TestRecipient:
    """A header is for one leader at one term."""

    async def test_a_header_replayed_to_a_new_leader_is_refused(self):
        header = sign(
            "GET", "/api/x", b"", audience=leader_proxy.audience_of("other", 7)
        )
        headers = {leader_proxy.PROXY_HEADER: header}
        newer = _LeaderSide()
        newer.term = 8
        elsewhere = _LeaderSide()
        elsewhere.holder = "someone-else"
        for lease in (newer, elsewhere):
            app = ProxySignature(echo, lease=lambda lease=lease: lease)
            status, response_headers, _ = await asgi(
                app, "GET", "/api/x", headers=headers
            )
            # Genuine, for another leader: a retry, not a refusal.
            assert status == 503 and dict(response_headers)[b"retry-after"] == b"3"
        app = ProxySignature(echo, lease=lambda: LEADER)
        assert (await asgi(app, "GET", "/api/x", headers=headers))[0] == 200


class TestBodies:
    async def test_a_client_that_leaves_mid_body_is_not_answered(self):
        sent = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/x",
            "raw_path": b"/api/x",
            "query_string": b"",
            "headers": [(leader_proxy.PROXY_HEADER.encode(), b"v1.1.n.00")],
            "scheme": "http",
            "state": {},
        }
        await ProxySignature(echo)(scope, receive, send)
        scope["headers"] = []
        await standby()(scope, receive, send)
        assert sent == []

    async def test_a_body_that_is_too_large_is_refused_by_both(self, monkeypatch):
        monkeypatch.setattr(leader_proxy, "MAX_BODY_BYTES", 4)
        headers = {leader_proxy.PROXY_HEADER: sign("POST", "/api/x", b"12345")}
        status, _, _ = await asgi(
            ProxySignature(echo), "POST", "/api/x", headers=headers, body=b"12345"
        )
        assert status == 403
        assert (await asgi(standby(), "POST", "/api/x", body=b"12345"))[0] == 413


class TestAudienceClaim:
    async def test_a_forged_audience_claim_is_a_403_not_a_retry(self):
        """The claim is read only after the MAC holds, so it cannot be used to
        provoke a 503 by anybody who cannot sign."""
        header = sign("GET", "/api/x", b"", audience="x|1")
        parts = header.split(".")
        parts[3] = "other|7".encode().hex()
        forged = ".".join(parts)
        app = ProxySignature(echo, lease=lambda: LEADER)
        status, _, _ = await asgi(
            app, "GET", "/api/x", headers={leader_proxy.PROXY_HEADER: forged}
        )
        assert status == 403

    def test_a_malformed_claim_is_refused(self):
        with pytest.raises(ProxyRefused, match="malformed"):
            verify("v1.1000.n.zz.00", "GET", "/", b"", key=KEY, now=1000)


class TestUpstreamTimeouts:
    async def test_a_leader_that_accepts_and_hangs_is_a_503(self, monkeypatch):
        monkeypatch.setattr(leader_proxy, "UPSTREAM_HEADER_SECONDS", 0.2)
        cancelled = asyncio.Event()

        async def hang(request):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        http = httpx.AsyncClient(transport=httpx.MockTransport(hang))
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        status, headers, _ = await asgi(app, "GET", "/api/x")
        assert status == 503 and dict(headers)[b"retry-after"] == b"3"
        assert cancelled.is_set()

    async def test_a_client_that_leaves_while_the_leader_hangs_stops_the_wait(
        self, monkeypatch
    ):
        monkeypatch.setattr(leader_proxy, "UPSTREAM_HEADER_SECONDS", 30)
        cancelled = asyncio.Event()

        async def hang(request):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        http = httpx.AsyncClient(transport=httpx.MockTransport(hang))
        app = LeaderProxy(local, client=lambda: http, lease=lambda: Lease())
        inbox = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if inbox:
                return inbox.pop(0)
            await asyncio.sleep(0.05)
            return {"type": "http.disconnect"}

        sent = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/x",
            "raw_path": b"/api/x",
            "query_string": b"",
            "headers": [],
            "scheme": "http",
            "state": {},
        }
        await asyncio.wait_for(app(scope, receive, send), 5)
        assert cancelled.is_set() and sent == []
