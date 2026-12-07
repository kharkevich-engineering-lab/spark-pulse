"""A node reports whether it reaches the Hub and its registries (#295)."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.app import create_app
from spark_pulse.config import config
from spark_pulse.mock import node_registry as mock_registry
from spark_pulse.mock import node_service as mock_service
from spark_pulse.mock import profiles
from spark_pulse.routers import settings as settings_router
from spark_pulse.tools import outbound


def _reset_worker():
    """No fan-out worker survives into the next test, and no state with it."""
    deadline = time.monotonic() + 5
    while outbound._running and time.monotonic() < deadline:  # noqa: SLF001
        time.sleep(0.01)
    with outbound._worker_lock:  # noqa: SLF001
        outbound._running = False  # noqa: SLF001
        outbound._dirty = False  # noqa: SLF001
        outbound._told = None  # noqa: SLF001
        outbound._failed = set()  # noqa: SLF001


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    mock_registry.reset()
    profiles.reset()
    monkeypatch.setitem(config._data, "models", {})
    monkeypatch.setitem(config._data, "image_registry", {})
    _reset_worker()
    yield
    _reset_worker()
    mock_registry.reset()
    profiles.reset()


@pytest.fixture
def client():
    return TestClient(create_app())


def _unreachable(reason):
    from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason

    return NodeUnreachable("n", UnreachableReason(reason))


def _op_error(message):
    from spark_pulse.agent.errors import NodeOperationError

    return NodeOperationError("n", "ValueError", message)


def _peer():
    return next(n for n in mock_registry.list_nodes() if not n.is_control_plane)


def _probes(record):
    node = tools.node_service.node_for(record.address, ssh_user="")
    return getattr(mock_service.docker_for(node), "outbound_probes", [])


class TestWhenToProbe:
    def test_nothing_reads_the_fact_by_default_so_the_welcome_asks_nothing(self):
        assert outbound.welcome_fields() == {}
        assert outbound.current_probe().enabled is False

    def test_downloading_on_a_node_makes_the_welcome_ask(self, monkeypatch):
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        fields = outbound.welcome_fields()
        assert fields["probe_outbound"] is True
        assert fields["hf_endpoints"] == ["https://huggingface.co"]

    def test_registry_host_off_makes_the_welcome_ask_for_the_upstream(
        self, monkeypatch
    ):
        monkeypatch.setitem(
            config._data,
            "image_registry",
            {"host": "off", "upstream": "https://ghcr.io"},
        )
        assert outbound.welcome_fields()["probe_registries"] == ["https://ghcr.io"]

    def test_download_on_control_reads_nothing(self, monkeypatch):
        monkeypatch.setitem(config._data, "models", {"download_on": "control"})
        assert outbound.welcome_fields() == {}

    def test_the_welcome_a_node_receives_carries_the_fields(self, monkeypatch):
        from spark_pulse.agent import servicer

        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        welcome = pb.Welcome(cluster_id="c", **servicer._outbound_fields())
        assert welcome.probe_outbound is True
        quiet = pb.Welcome(cluster_id="c")
        assert quiet.probe_outbound is False


class TestSettingsChange:
    def test_turning_download_on_to_auto_tells_every_node_without_a_reconnect(
        self, monkeypatch
    ):
        before = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        told = outbound.apply_settings_change(before, outbound.current_probe())
        assert told == len(mock_registry.list_nodes())
        sent = _probes(_peer())[-1]
        assert sent["periodic"] is True and sent["stop"] is False

    def test_turning_it_back_stops_the_checks(self, monkeypatch):
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        before = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "control"})
        outbound.apply_settings_change(before, outbound.current_probe())
        assert _probes(_peer())[-1]["stop"] is True

    def test_an_unrelated_save_sends_nothing(self):
        probe = outbound.current_probe()
        seen = len(_probes(_peer()))
        assert outbound.apply_settings_change(probe, outbound.current_probe()) == 0
        assert len(_probes(_peer())) == seen

    def test_the_settings_route_does_it_on_save(self, client, monkeypatch):
        monkeypatch.setattr(
            settings_router,
            "_ALLOWED_SETTING_KEYS",
            settings_router._ALLOWED_SETTING_KEYS | {"models"},
        )
        monkeypatch.setattr(config, "update", lambda **kw: config._data.update(kw))
        seen = len(_probes(_peer()))
        response = client.put("/api/settings", json={"models": {"download_on": "auto"}})
        assert response.status_code == 200, response.text
        for _ in range(100):
            if len(_probes(_peer())) > seen:
                break
            time.sleep(0.02)
        assert _probes(_peer())[-1]["periodic"] is True


class TestUpstream:
    def test_an_unset_upstream_is_the_registrys_default(self, monkeypatch):
        monkeypatch.setitem(config._data, "image_registry", {"host": "off"})
        assert outbound.current_probe().registries == ("https://ghcr.io",)

    def test_a_configured_upstream_wins(self, monkeypatch):
        monkeypatch.setitem(
            config._data,
            "image_registry",
            {"host": "off", "upstream": "https://nvcr.io"},
        )
        assert outbound.current_probe().registries == ("https://nvcr.io",)


class TestStale:
    def _facts(self, age, checked_unix=None):
        return pb.NodeFacts(
            outbound=pb.OutboundReach(
                huggingface="reachable",
                age_seconds=age,
                checked_unix=int(time.time()) if checked_unix is None else checked_unix,
            )
        )

    def test_a_fresh_reading_is_shown(self):
        assert outbound.reach_payload(self._facts(60))["huggingface"] == "reachable"

    def test_one_older_than_twice_the_interval_is_unknown(self):
        old = self._facts(outbound.STALE_SECONDS + 60)
        assert outbound.reach_payload(old)["huggingface"] == "unknown"
        assert outbound.reach_payload(old)["checked_unix"] == 0

    def test_facts_received_long_ago_age_the_reading(self):
        facts = self._facts(60)
        assert (
            outbound.reach_payload(facts, received_age=outbound.STALE_SECONDS)[
                "huggingface"
            ]
            == "unknown"
        )

    def test_a_node_clock_thirty_minutes_slow_does_not_make_a_fresh_reading_stale(
        self,
    ):
        slow = int(time.time()) - 30 * 60
        assert (
            outbound.reach_payload(self._facts(5, slow))["huggingface"] == "reachable"
        )

    def test_a_node_clock_thirty_minutes_fast_does_not_hide_a_stale_one(self):
        fast = int(time.time()) + 30 * 60
        old = self._facts(outbound.STALE_SECONDS + 60, fast)
        assert outbound.reach_payload(old)["huggingface"] == "unknown"


class TestUrls:
    def test_a_scheme_is_kept_and_a_bare_host_stays_bare(self, monkeypatch):
        def hosts(upstream):
            monkeypatch.setitem(
                config._data, "image_registry", {"host": "off", "upstream": upstream}
            )
            return outbound.current_probe().registries

        assert hosts("http://mirror:5000/") == ("http://mirror:5000",)
        assert hosts("https://ghcr.io") == ("https://ghcr.io",)
        assert hosts("ghcr.io") == ("ghcr.io",)


class TestBackground:
    def test_a_slow_node_does_not_delay_the_save(self, client, monkeypatch):
        import threading

        release = threading.Event()
        started = threading.Event()

        def slow(before, after, **_kw):
            started.set()
            release.wait(5)

        monkeypatch.setattr(outbound, "apply_settings_change", slow)
        monkeypatch.setattr(
            settings_router,
            "_ALLOWED_SETTING_KEYS",
            settings_router._ALLOWED_SETTING_KEYS | {"models"},
        )
        monkeypatch.setattr(config, "update", lambda **kw: config._data.update(kw))
        began = time.monotonic()
        response = client.put("/api/settings", json={"models": {"download_on": "auto"}})
        took = time.monotonic() - began
        try:
            assert response.status_code == 200
            assert took < 2
            assert started.wait(2)
        finally:
            release.set()

    def test_two_quick_saves_end_with_the_agents_on_the_latest(self, monkeypatch):
        import threading

        monkeypatch.setattr(outbound, "_running", False)
        monkeypatch.setattr(outbound, "_dirty", False)
        sent = []
        gate = threading.Event()

        def record(before, after, **_kw):
            sent.append(after.key())
            if len(sent) == 1:
                gate.wait(5)  # the first send is slow, the second save lands

        monkeypatch.setattr(outbound, "apply_settings_change", record)
        off = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        first = outbound.current_probe()
        outbound.apply_in_background(off, first)
        for _ in range(100):
            if sent:
                break
            time.sleep(0.02)
        monkeypatch.setitem(
            config._data, "image_registry", {"host": "off", "upstream": "http://m:5000"}
        )
        latest = outbound.current_probe()
        outbound.apply_in_background(first, latest)
        gate.set()
        for _ in range(100):
            if len(sent) >= 2 and not outbound._running:
                break
            time.sleep(0.02)
        assert sent[-1] == latest.key()
        assert not outbound._running

    def test_a_node_that_fails_once_is_retried_and_ends_on_the_latest(
        self, monkeypatch
    ):
        import time as _time

        monkeypatch.setattr(outbound, "_running", False)
        monkeypatch.setattr(outbound, "_dirty", False)
        monkeypatch.setattr(outbound, "_sleep", lambda _s: None)
        peer = _peer()
        calls: list[tuple[str, bool]] = []
        failed_once = []

        class Service:
            def __init__(self, address):
                self.address = address

            def probe_outbound(self, registries, periodic, endpoints, stop):
                if self.address == peer.address and not failed_once:
                    failed_once.append(1)
                    raise OSError("agent unreachable")
                calls.append((self.address, bool(stop)))

        monkeypatch.setattr(
            tools.node_service,
            "NodeServices",
            lambda: (lambda node: Service(node.address)),
        )
        off = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        outbound.apply_in_background(off, outbound.current_probe())
        for _ in range(200):
            if not outbound._running:
                break
            _time.sleep(0.02)
        assert failed_once
        assert (peer.address, False) in calls  # the retry reached it
        assert not outbound._failed

    @pytest.mark.parametrize(
        "make, retried",
        [
            (lambda: _unreachable("not_connected"), False),
            (lambda: _unreachable("shutting_down"), False),
            (lambda: _op_error("command carries no op"), False),
            (lambda: _unreachable("disconnected"), True),
            (lambda: _unreachable("timed_out"), True),
            (lambda: OSError("connection reset"), True),
            (lambda: TimeoutError("slow"), True),
            (lambda: RuntimeError("a bug"), False),
        ],
    )
    def test_only_transient_failures_are_retried(self, monkeypatch, make, retried):
        monkeypatch.setattr(outbound, "_sleep", lambda _s: None)
        peer = _peer()
        attempts: list[str] = []

        class Service:
            def __init__(self, address):
                self.address = address

            def probe_outbound(self, registries, periodic, endpoints, stop):
                if self.address == peer.address:
                    attempts.append(self.address)
                    raise make()

        monkeypatch.setattr(
            tools.node_service,
            "NodeServices",
            lambda: (lambda node: Service(node.address)),
        )
        failed: set[str] = set()
        off = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        outbound.apply_settings_change(off, outbound.current_probe(), failed=failed)
        assert (peer.id in failed) is retried
        assert len(attempts) == 1

    def test_a_save_during_a_backoff_is_sent_promptly(self, monkeypatch):
        import threading

        monkeypatch.setattr(outbound, "_BACKOFF", (30.0,))
        peer = _peer()
        sent: list[tuple[str, tuple[str, ...]]] = []
        second = threading.Event()

        class Service:
            def __init__(self, address):
                self.address = address

            def probe_outbound(self, registries, periodic, endpoints, stop):
                if self.address != peer.address:
                    return
                sent.append((self.address, tuple(endpoints)))
                if len(sent) == 1:
                    raise OSError("down")  # the first send fails: 30s backoff
                second.set()

        monkeypatch.setattr(
            tools.node_service,
            "NodeServices",
            lambda: (lambda node: Service(node.address)),
        )
        off = outbound.current_probe()
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        outbound.apply_in_background(off, outbound.current_probe())
        for _ in range(200):  # wait until the worker is in its backoff
            if sent:
                break
            time.sleep(0.01)
        time.sleep(0.1)
        before = time.monotonic()
        monkeypatch.setitem(
            config._data, "model_sources", [{"type": "hf_hub", "endpoint": "https://m"}]
        )
        outbound.apply_in_background(off, outbound.current_probe())
        assert second.wait(5)
        assert time.monotonic() - before < 5  # not the 30 seconds of the backoff
        assert sent[-1][1] == ("https://m",)

    def test_a_changed_mirror_reaches_the_agents(self, client, monkeypatch):
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        peer = _peer()
        seen = len(_probes(peer))

        def save(sources):
            config._data["model_sources"] = sources
            return sources

        monkeypatch.setattr(tools.models, "save_sources", save)
        done = []
        real = outbound.apply_settings_change
        monkeypatch.setattr(
            outbound,
            "apply_settings_change",
            lambda b, a, **kw: done.append(real(b, a, **kw)),
        )
        response = client.put(
            "/api/models/sources",
            json={
                "sources": [
                    {
                        "name": "m",
                        "type": "hf_hub",
                        "endpoint": "https://mirror.example",
                    }
                ]
            },
        )
        assert response.status_code == 200
        for _ in range(100):
            if done:
                break
            time.sleep(0.02)
        assert done
        assert _probes(peer)[seen]["hf_endpoints"] == ["https://mirror.example"]


class TestEndpoints:
    def test_every_distinct_hub_endpoint_is_probed(self, monkeypatch):
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        monkeypatch.setattr(
            type(config),
            "model_sources",
            property(
                lambda self: [
                    {"name": "a", "type": "hf_hub", "endpoint": "https://hf.example"},
                    {"name": "b", "type": "hf_hub", "endpoint": "https://hf.example"},
                    {
                        "name": "c",
                        "type": "hf_hub",
                        "endpoint": "https://mirror.example",
                    },
                    {"name": "d", "type": "local_path", "path": "/x"},
                ]
            ),
        )
        assert outbound.welcome_fields()["hf_endpoints"] == [
            "https://hf.example",
            "https://mirror.example",
        ]

    def test_an_empty_endpoint_is_the_public_hub_before_de_duplicating(
        self, monkeypatch
    ):
        monkeypatch.setitem(config._data, "models", {"download_on": "auto"})
        monkeypatch.setattr(
            type(config),
            "model_sources",
            property(
                lambda self: [
                    {"name": "a", "type": "hf_hub", "endpoint": ""},
                    {
                        "name": "b",
                        "type": "hf_hub",
                        "endpoint": "https://huggingface.co",
                    },
                    {"name": "c", "type": "hf_hub"},
                ]
            ),
        )
        assert outbound.welcome_fields()["hf_endpoints"] == ["https://huggingface.co"]

    def test_the_line_reports_each_endpoint_and_the_detail(self):
        facts = pb.NodeFacts(
            outbound=pb.OutboundReach(
                huggingface="reachable",
                hubs=[
                    pb.RegistryReach(
                        host="https://hf.corp",
                        state="reachable",
                        detail="certificate not trusted",
                    )
                ],
                checked_unix=int(time.time()),
            )
        )
        hubs = outbound.reach_payload(facts)["hubs"]
        assert hubs == [
            {
                "host": "https://hf.corp",
                "state": "reachable",
                "detail": "certificate not trusted",
            }
        ]


class TestReporting:
    def test_an_older_agent_or_no_check_is_unknown_never_unreachable(self):
        reach = outbound.reach_payload(pb.NodeFacts())
        assert reach == {
            "huggingface": "unknown",
            "hubs": [],
            "registries": [],
            "checked_unix": 0,
            "via_proxy": False,
        }
        assert outbound.reach_payload(None)["huggingface"] == "unknown"

    def test_a_node_without_internet_reports_unreachable(self):
        facts = pb.NodeFacts(
            outbound=pb.OutboundReach(
                huggingface="unreachable",
                registries=[pb.RegistryReach(host="ghcr.io", state="unreachable")],
                checked_unix=int(time.time()),
            )
        )
        reach = outbound.reach_payload(facts)
        assert reach["huggingface"] == "unreachable"
        assert reach["registries"] == [
            {"host": "ghcr.io", "state": "unreachable", "detail": ""}
        ]

    def test_the_offline_profile_reports_it_through_facts_for(self):
        peer = _peer()
        profiles.use(peer.address, profiles.OFFLINE)
        facts = tools.node_facts.facts_for(peer.id)
        assert outbound.reach_payload(facts)["huggingface"] == "unreachable"

    def test_nodes_carry_it(self, client):
        peer = _peer()
        profiles.use(peer.address, profiles.OFFLINE)
        body = client.get(f"/api/nodes/{peer.id}").json()
        assert body["outbound"]["huggingface"] == "unreachable"
        listed = client.get("/api/nodes").json()
        assert all("outbound" in n for n in listed)
        control = next(n for n in listed if n["is_control_plane"])
        assert control["outbound"]["huggingface"] == "unknown"


class TestRoute:
    def test_check_now_answers_with_the_nodes_own_reading(self, client):
        peer = _peer()
        profiles.use(peer.address, profiles.OFFLINE)
        response = client.post(f"/api/nodes/{peer.id}/outbound-probe")
        assert response.status_code == 200, response.text
        assert response.json()["huggingface"] == "unreachable"
        assert _probes(peer)[-1]["periodic"] is False

    def test_an_online_node_is_reachable_and_names_its_registries(
        self, client, monkeypatch
    ):
        monkeypatch.setitem(
            config._data,
            "image_registry",
            {"host": "off", "upstream": "https://ghcr.io"},
        )
        response = client.post(f"/api/nodes/{_peer().id}/outbound-probe")
        assert response.json()["huggingface"] == "reachable"
        assert response.json()["registries"] == [
            {"host": "https://ghcr.io", "state": "reachable", "detail": ""}
        ]

    def test_an_unknown_node_is_a_404(self, client):
        assert client.post("/api/nodes/nope/outbound-probe").status_code == 404

    def test_a_node_that_cannot_be_asked_is_a_502_not_unreachable(
        self, client, monkeypatch
    ):
        def boom(*_a, **_k):
            raise RuntimeError("command carries no op")

        monkeypatch.setattr(outbound, "probe_node", boom)
        response = client.post(f"/api/nodes/{_peer().id}/outbound-probe")
        assert response.status_code == 502
        assert "too old" in response.json()["detail"]
