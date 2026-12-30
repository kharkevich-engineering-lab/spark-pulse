"""The history of each node's GPU and memory (``tools/usage_history.py``).

As with the pressure series, what matters is absence: a figure a device does
not report is ``None``, and a node that cannot be asked adds no reading.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.app import create_app
from spark_pulse.tools import host_signals, usage_history

GIB = 1024**3


def _stats(*gpus: pb.GpuStat, used: int = 10, total: int = 128) -> pb.NodeStats:
    return pb.NodeStats(
        gpus=gpus,
        memory=pb.MemoryStat(
            total_bytes=total * GIB,
            used_bytes=used * GIB,
            available_bytes=(total - used) * GIB,
        ),
    )


GB10 = pb.GpuStat(
    uuid="u", utilization_percent=96, temperature_celsius=61, power_watts=48.5
)
CARD = pb.GpuStat(
    uuid="c",
    utilization_percent=5,
    memory_total_bytes=12 * GIB,
    memory_used_bytes=3 * GIB,
)


class Service:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.includes: list[list[str]] = []

    def get_node_stats(self, include=(), **_):
        self.includes.append(list(include))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def sampler():
    return usage_history.UsageSampler()


def _sample(sampler, service, monkeypatch, at):
    monkeypatch.setattr(host_signals, "_now", lambda: at)
    return sampler.sample_node("n1", object(), lambda _node: service)


def test_a_reading_carries_what_the_node_reports_and_no_zeros(sampler, monkeypatch):
    service = Service(_stats(GB10, CARD))
    _sample(sampler, service, monkeypatch, 100.0)
    assert service.includes == [["gpus", "memory", "fabric", "load"]]
    shown = sampler.snapshot("n1")
    assert shown["available"] is True and shown["reason"] is None
    (reading,) = shown["series"]
    assert (reading["t"], reading["memory_used"], reading["memory_total"]) == (
        100.0,
        10 * 1024,
        128 * 1024,
    )
    unified, card = reading["gpus"]
    # A GB10's memory is the host's: absent, not zero.
    assert unified == {
        "uuid": "u",
        "utilization": 96,
        "temperature": 61,
        "power": 48.5,
        "memory_used": None,
        "memory_total": None,
    }
    assert card["temperature"] is None and card["power"] is None
    assert (card["memory_used"], card["memory_total"]) == (3 * 1024, 12 * 1024)


def test_a_silent_node_keeps_its_readings_and_adds_none(sampler, monkeypatch):
    service = Service(_stats(GB10), RuntimeError("agent gone"))
    _sample(sampler, service, monkeypatch, 0.0)
    assert _sample(sampler, service, monkeypatch, 10.0) is None
    shown = sampler.snapshot("n1")
    assert shown["available"] is False
    assert shown["reason"] == host_signals.REASON_UNREACHABLE
    assert "agent gone" in shown["detail"]
    assert [r["t"] for r in shown["series"]] == [0.0]


def test_an_answer_with_nothing_in_it_is_no_reading(sampler, monkeypatch):
    assert _sample(sampler, Service(pb.NodeStats()), monkeypatch, 0.0) is None
    shown = sampler.snapshot("n1")
    assert shown["series"] == []
    assert (shown["available"], shown["reason"]) == (False, "no_data")


def test_a_gpu_that_could_not_be_read_says_why(sampler, monkeypatch):
    failed = _stats()
    failed.unavailable.append("GPUs: nvidia-smi timed out")
    _sample(sampler, Service(failed), monkeypatch, 0.0)
    shown = sampler.snapshot("n1")
    # The memory is still a reading; what stopped is named.
    assert len(shown["series"]) == 1
    assert shown["available"] is False
    assert shown["detail"] == "GPUs: nvidia-smi timed out"


def test_a_node_never_sampled_says_so(sampler):
    assert sampler.snapshot("n1")["reason"] == host_signals.REASON_NO_SAMPLE


def test_the_window_and_since_trim_and_the_ring_is_an_hour(monkeypatch):
    small = usage_history.UsageSampler(ring_size=3)
    service = Service(*[_stats(GB10) for _ in range(4)])
    for at in (0.0, 10.0, 20.0, 30.0):
        _sample(small, service, monkeypatch, at)

    def times(**kw):
        return [r["t"] for r in small.snapshot("n1", **kw)["series"]]

    assert times() == [10.0, 20.0, 30.0]
    assert times(window=10.0) == [20.0, 30.0]
    assert times(since=20.0) == [30.0]
    assert usage_history.SAMPLE_INTERVAL_SECONDS * usage_history.RING_SIZE == 3600


def test_a_node_that_left_the_registry_is_forgotten(sampler, monkeypatch):
    _sample(sampler, Service(_stats(GB10)), monkeypatch, 0.0)
    monkeypatch.setattr(tools.node_stats, "_registry_nodes", lambda: [])
    sampler.sample_once()
    assert sampler.snapshot("n1")["series"] == []


def test_the_route_answers_for_every_node_or_one(monkeypatch):
    monkeypatch.setattr(usage_history, "start_sampler", lambda: None)
    usage_history.stop_sampler()
    try:
        with TestClient(create_app()) as client:
            assert all(
                n["reason"] == host_signals.REASON_NO_SAMPLE
                for n in client.get("/api/memory/history").json()["nodes"]
            )
            usage_history.get_sampler().sample_once()
            body = client.get("/api/memory/history").json()
            assert body["step_seconds"] is None
            assert body["now"] >= body["started_at"]
            first = body["nodes"][0]
            assert first["available"] and len(first["series"]) == 1
            assert first["series"][0]["gpus"]
            one = client.get(f"/api/memory/history?node_id={first['id']}").json()
            assert [n["id"] for n in one["nodes"]] == [first["id"]]
            newest = first["series"][0]["t"]
            after = client.get(f"/api/memory/history?since={newest}").json()
            assert after["nodes"][0]["series"] == []
            assert client.get("/api/memory/history?window=2592001").status_code == 422
            assert client.get("/api/memory/history?node_id=x").status_code == 404
    finally:
        usage_history.stop_sampler()


def _port(tx, rx=0, net=0, up=True, hca="rocep1s0f1") -> pb.FabricPortStat:
    port = pb.FabricPortStat(
        hca=hca, netdev="enp1s0f1np1", is_up=up, net_tx_bytes=net, net_rx_bytes=0
    )
    if up:
        port.speed_mbps = 200_000
    if tx is not None:
        port.rdma_tx_bytes, port.rdma_rx_bytes = tx, rx
    return port


def _fabric(*ports, uptime=0.0) -> pb.NodeStats:
    stats = _stats()
    stats.fabric.SetInParent()
    stats.fabric.uptime_ms = int(uptime * 1000)
    stats.fabric.ports.extend(ports)
    return stats


def test_a_ports_rate_adds_rdma_and_the_kernels_traffic(sampler, monkeypatch):
    gb = 10**9
    down = _port(0, up=False, hca="rocep1s0f0")
    service = Service(
        _fabric(_port(5 * gb), down, uptime=100),
        _fabric(_port(11 * gb, gb, net=gb // 2), down, uptime=110),
    )
    first = _sample(sampler, service, monkeypatch, 0.0)
    assert [(p["tx"], p["rx"]) for p in first.fabric] == [(None, None)]
    # The second answer was asked for late; the node's own ten seconds count.
    _sample(sampler, service, monkeypatch, 13.0)
    # The port with no cable is not a line, and the raw counters stay inside.
    (reading,) = sampler.snapshot("n1", since=0.0)["series"]
    assert set(reading) == {
        "t",
        "memory_used",
        "memory_total",
        "cpu",
        "cpu_busiest_core",
        "hottest_sensor",
        "gpus",
        "fabric",
    }
    assert reading["fabric"] == [
        {
            "hca": "rocep1s0f1",
            "netdev": "enp1s0f1np1",
            "speed": 200.0,
            "tx": 5.2,
            "rx": 0.8,
        }
    ]


@pytest.mark.parametrize(
    "after, at",
    [
        # The RDMA count went back; the kernel's did, under more RDMA; the node
        # rebooted; too long since the last reading; the count was not read.
        (_fabric(_port(50, net=500), uptime=110), 10.0),
        (_fabric(_port(9000, net=10), uptime=110), 10.0),
        (_fabric(_port(9000, net=500), uptime=5), 10.0),
        (_fabric(_port(9000, net=500), uptime=200), 100.0),
        (_fabric(_port(None, net=500), uptime=110), 10.0),
    ],
)
def test_a_rate_that_cannot_be_known_is_not_claimed(sampler, monkeypatch, after, at):
    service = Service(_fabric(_port(100, net=400), uptime=100), after)
    _sample(sampler, service, monkeypatch, 0.0)
    assert _sample(sampler, service, monkeypatch, at).fabric[0]["tx"] is None


def test_a_port_with_no_interface_carries_rdma_only():
    def stats(sent, uptime):
        port = pb.FabricPortStat(
            hca="h", is_up=True, rdma_tx_bytes=sent, rdma_rx_bytes=0
        )
        return _fabric(port, uptime=uptime)

    first = usage_history.reading_from(0.0, stats(0, 1))
    second = usage_history.reading_from(10.0, stats(10**9, 2), first)
    assert second.fabric[0]["tx"] == 8.0


def test_an_older_agent_says_nothing_of_the_fabric(sampler, monkeypatch):
    service = Service(_stats(GB10), _fabric())
    assert _sample(sampler, service, monkeypatch, 0.0).fabric is None
    # A node that looked and has no port with a link is an answer.
    assert _sample(sampler, service, monkeypatch, 10.0).fabric == []


def test_the_simulated_ports_carry_traffic():
    sampler = usage_history.UsageSampler()
    record = tools.node_registry.list_nodes()[0]
    node = tools.node_stats._node_for(record)
    resolve = tools.node_stats._services(None)
    assert sampler.sample_node("n", node, resolve).fabric
    time.sleep(0.05)
    assert all(
        p["tx"] is not None for p in sampler.sample_node("n", node, resolve).fabric
    )


def test_the_cpu_readings_are_kept_and_an_unknown_one_is_none_not_zero(
    sampler, monkeypatch
):
    answered = _stats(GB10)
    answered.cpu_percent = 5.0
    answered.cpu_busiest_core_percent = 100.0
    service = Service(answered, _stats(GB10))
    _sample(sampler, service, monkeypatch, 0.0)
    # The first read of an agent, or an agent older than the fields: unset.
    _sample(sampler, service, monkeypatch, 10.0)
    first, second = sampler.snapshot("n1")["series"]
    assert (first["cpu"], first["cpu_busiest_core"]) == (5.0, 100.0)
    assert (second["cpu"], second["cpu_busiest_core"]) == (None, None)


def test_a_zero_percent_cpu_reading_is_a_reading(sampler, monkeypatch):
    idle = _stats(GB10)
    idle.cpu_percent = 0.0
    idle.cpu_busiest_core_percent = 0.0
    _sample(sampler, Service(idle), monkeypatch, 0.0)
    (reading,) = sampler.snapshot("n1")["series"]
    assert (reading["cpu"], reading["cpu_busiest_core"]) == (0.0, 0.0)


def test_the_hottest_sensor_is_a_line_and_an_unread_one_is_none(sampler, monkeypatch):
    hot = _stats(GB10)
    hot.hottest_sensor_celsius = 71.04
    hot.hottest_sensor_name = "acpitz (thermal_zone3)"
    service = Service(hot, _stats(GB10))
    _sample(sampler, service, monkeypatch, 0.0)
    _sample(sampler, service, monkeypatch, 10.0)
    first, second = sampler.snapshot("n1")["series"]
    assert first["hottest_sensor"] == 71.0
    assert second["hottest_sensor"] is None
