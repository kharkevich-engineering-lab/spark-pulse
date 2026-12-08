"""The ``CheckNode`` wire and the simulated agent that answers it (#364, #365).

The Rust agent judges a node (its own tests run over fixture trees); the
simulated one judges a ``SimHost`` the same way, so a test of the pre-flight
runs the real control-plane code over what the wire carries. These hold the
wire's round trip and the simulated judgments the pre-flight's parity rests on.
"""

from __future__ import annotations

from spark_pulse.agent import checks as nc
from spark_pulse.mock import node_checks as simulated


def test_a_request_survives_the_wire():
    request = nc.CheckRequest(
        checks=[nc.GPU, nc.PORTS, nc.DISK],
        ports=[(9000, "api", True), (29501, "rendezvous", False)],
        netdevs=["enp1s0f1np1"],
        ibdevs=["rocep1s0f1"],
        paths=[("/var/lib/docker", "image_store", 100), ("/hub", "model", 200)],
        disk_headroom=1.25,
        shape_fragmented_below_percent=50.0,
        shape_min_free_bytes=1 << 30,
        shape_huge_block_bytes=2 << 20,
    )
    assert nc.CheckRequest.from_pb(request.to_pb()) == request


def test_a_reply_survives_the_wire_with_typed_readings():
    reply = nc.NodeChecks(
        findings=[
            nc.Finding(
                "gpu",
                "gpu",
                nc.STATUS_OK,
                "gpu.unified",
                "",
                {
                    "n": 1,
                    "ratio": 0.5,
                    "name": "GB10",
                    "ok": True,
                    "ports": ["22", "80"],
                },
            )
        ],
        gpus=[nc.Gpu(0, "NVIDIA GB10", None, None)],
        mem_total_bytes=1024,
        listening_read=True,
        listening=[22, 8000],
        runtime="docker",
        storage_root="/var/lib/docker",
    )
    got = nc.NodeChecks.from_pb(reply.to_pb())
    assert got.findings[0].readings == reply.findings[0].readings
    assert got.findings[0].reason == "gpu.unified"
    # ``[N/A]`` stays not-reported across the wire, never zero.
    assert got.gpus[0].memory_total_mib is None
    assert got.listening == [22, 8000] and got.listening_read is True
    assert (got.runtime, got.storage_root) == ("docker", "/var/lib/docker")


def test_a_gb10_row_is_unified_memory_not_zero():
    host = simulated.SimHost(gpus=(nc.Gpu(0, "NVIDIA GB10"),))
    reply = simulated.answer(nc.CheckRequest(checks=[nc.GPU]), host)
    finding = reply.of_check(nc.GPU)[0]
    assert finding.reason == "gpu.unified"
    assert reply.gpus[0].memory_free_mib is None


def test_listening_ports_that_cannot_be_read_are_not_free():
    host = simulated.SimHost(listening=None)
    reply = simulated.answer(
        nc.CheckRequest(checks=[nc.PORTS], ports=[(9000, "api", True)]), host
    )
    assert reply.listening_read is False
    assert reply.of_check(nc.PORTS)[0].reason == "ports.unreadable"


def test_a_taken_port_is_bound_and_a_taken_nonfatal_one_is_not_fatal():
    host = simulated.SimHost(listening=(9000, 29501))
    reply = simulated.answer(
        nc.CheckRequest(
            checks=[nc.PORTS],
            ports=[(9000, "api", True), (29501, "rendezvous", False)],
        ),
        host,
    )
    reasons = {f.subject or f.check: f.reason for f in reply.of_check(nc.PORTS)}
    assert "ports.bound" in reasons.values()
    assert "ports.bound_nonfatal" in reasons.values()
