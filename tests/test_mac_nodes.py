"""What the control plane does not ask of a Mac (#519)."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import helper_pb2
from spark_pulse.app import create_app
from spark_pulse.routers import fabric as fabric_router
from spark_pulse.tools import agent_update, intent, recipe_fit
from spark_pulse.tools.runtime_errors import NativeRuntimeError

SOLO = {"id": "r", "name": "r"}


def _engine(name="llama-cpp"):
    from spark_pulse.engines import get_registry

    return get_registry().engine(name, "default")


@pytest.fixture
def client():
    return TestClient(create_app())


@pytest.fixture
def mac(monkeypatch):
    """A registered peer whose agent says it is a Mac, beside this machine."""
    node = tools.node_registry.add_node(name="mini", address="10.9.0.7")
    real = tools.node_facts.facts_for

    def facts_for(node_id):
        if node_id == node.id:
            return SimpleNamespace(platform="darwin/arm64")
        return real(node_id)

    monkeypatch.setattr(tools.node_facts, "facts_for", facts_for)
    return tools.node_registry.get_node(node.id)


def test_only_a_node_that_said_so_is_a_mac(mac):
    assert tools.node_facts.is_mac(mac.id)
    assert not tools.node_facts.is_mac("nobody")
    assert not tools.node_facts.facts_are_mac(None)
    assert not tools.node_facts.facts_are_mac(SimpleNamespace(platform="linux/arm64"))


def test_a_mac_that_went_offline_is_still_a_mac(monkeypatch):
    """A sleeping Mac must not become capacity again, or be deployed to."""
    from spark_pulse.agent import runtime as agent_runtime

    node = tools.node_registry.add_node(name="mini", address="10.9.0.8")
    entry = SimpleNamespace(summary={"platform": "darwin/arm64"})
    ledger = SimpleNamespace(get=lambda i: entry if i == node.id else None)
    runtime = SimpleNamespace(
        server=SimpleNamespace(ledger=ledger),
        hub=SimpleNamespace(get=lambda _i: None),
        control_node_id="",
    )
    monkeypatch.setattr(agent_runtime, "current", lambda: runtime)
    assert tools.node_facts.facts_for(node.id) is None
    assert tools.node_facts.platform_of(node.id) == "darwin/arm64"
    assert tools.node_facts.is_mac(node.id)
    assert tools.node_facts.without_macs([node]) == []


def test_a_run_spanning_a_mac_is_refused(mac):
    with pytest.raises(NativeRuntimeError, match="takes that one node"):
        intent._mac_build(_engine(), "r", SOLO, [mac.address, "10.9.0.9"])


def test_an_engine_without_a_build_for_a_mac_is_refused(mac):
    with pytest.raises(NativeRuntimeError, match="no build for darwin/arm64"):
        intent._mac_build(_engine("vllm"), "r", SOLO, [mac.address])


def test_only_a_mac_gets_the_build(mac):
    assert intent._mac_build(_engine(), "r", SOLO, [mac.address])["entry"]
    assert intent._mac_build(_engine(), "r", SOLO, ["10.9.0.9"]) is None
    assert intent._mac_build(_engine(), "r", SOLO, []) is None


def test_a_mac_counts_only_when_it_is_named(mac):
    """The Recipes page judges a recipe on it; an unnamed run never lands there."""
    listed = {n.id: n for n in recipe_fit.fleet() or []}
    assert listed[mac.id].platform == "darwin/arm64"
    assert mac.id not in {n.id for n in recipe_fit.platforms_of([])}
    assert [n.id for n in recipe_fit.platforms_of([mac.address])] == [mac.id]


def test_a_mac_is_left_out_of_the_fabric_plan(mac):
    assert mac.id not in {f.node_id for f in fabric_router._node_fabrics(None)}


def test_a_macs_gpu_limit_is_set_by_its_helper_which_holds_the_bounds(
    client, mac, monkeypatch
):
    asked: list[int] = []

    def answer(node, request, **_kw):
        asked.append(request.limit_mb)
        if request.limit_mb > 13_312:
            raise tools.helper.HelperRefused("INVALID_ARGUMENT", "8192 to 13312 MB")
        if request.limit_mb == 9_000:
            raise tools.helper.HelperUnavailable("ACTIONS", "ABSENT", "not here")
        if request.limit_mb == 9_001:
            raise tools.helper.HelperOutcomeUnknown("ACTIONS", "no answer in time")
        return helper_pb2.GpuWiredLimitSet(limit_mb=request.limit_mb)

    monkeypatch.setattr(tools.helper, "invoke", answer)

    def post(node_id, mb):
        return client.post(
            f"/api/nodes/{node_id}/gpu-wired-limit", json={"limit_mb": mb}
        )

    assert post(mac.id, 13_000).json() == {"limit_mb": 13_000}
    assert post(mac.id, 0).json() == {"limit_mb": 0}
    refused = post(mac.id, 16_000)
    assert refused.status_code == 400 and "13312" in refused.json()["detail"]
    assert post(mac.id, 9_000).status_code == 409
    silent = post(mac.id, 9_001)
    assert silent.status_code == 502 and "may have been set" in silent.json()["detail"]
    assert post(mac.id, -1).status_code == 422
    # A Spark is refused before anything is asked of it.
    spark = tools.node_registry.add_node(name="spark", address="10.9.0.9")
    assert post(spark.id, 13_000).status_code == 400
    assert asked == [13_000, 0, 16_000, 9_000, 9_001]


async def test_the_doctor_reads_a_macs_one_unit(monkeypatch):
    from spark_pulse.agent import doctor

    class Ops:
        def __init__(self, *_a, **_k):
            pass

        async def get_helper_status(self):
            return pb.HelperStatus(
                units=[
                    pb.UnitStatus(
                        unit=helper_pb2.ACTIONS, state=pb.UnitStatus.State.ABSENT
                    )
                ]
            )

    monkeypatch.setattr(doctor, "NodeOperations", Ops)
    report = doctor.DoctorReport(node_id="n", host="")
    report.system = "darwin"
    await doctor._check_helper(
        SimpleNamespace(hub=None),  # type: ignore[arg-type]
        "n",
        None,
        report,
        facts=SimpleNamespace(platform="darwin/arm64"),
        ssh=False,
    )
    (finding,) = report.findings
    assert (finding.check, finding.status) == ("helper-actions", "ok")
    assert "turning sleep off" in finding.detail


def test_a_macs_helper_has_one_unit(client, mac):
    helper = client.get(f"/api/nodes/{mac.id}/helper")
    assert helper.status_code == 200
    assert [u["unit"] for u in helper.json()["units"]] == ["ACTIONS"]
    listed = {n["id"]: n for n in client.get("/api/nodes").json()}
    assert listed[mac.id]["platform"] == "darwin/arm64"


# ── The simulated Mac (#522) ─────────────────────────────────────────────────


@pytest.fixture
def mixed(monkeypatch):
    """A Spark and a Mac: ``SPARK_PULSE_SIM_FLEET=mixed-mac``."""
    from spark_pulse.mock import node_registry as mock_registry

    monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "mixed-mac")
    mock_registry.reset()
    yield next(n for n in tools.node_registry.list_nodes() if n.name == "mac-mini")
    monkeypatch.delenv("SPARK_PULSE_SIM_FLEET")
    mock_registry.reset()


def test_the_mixed_fleet_has_one_mac(client, mixed):
    platforms = {n["name"]: n["platform"] for n in client.get("/api/nodes").json()}
    assert platforms["mac-mini"] == "darwin/arm64"
    assert not platforms["spark-01"].startswith("darwin/")


def test_a_simulated_mac_reports_what_a_mac_does(client, mixed):
    nodes = {n["id"]: n for n in client.get("/api/memory").json()["nodes"]}
    mac = nodes[mixed.id]
    assert mac["mac_pressure"]["level"] == "normal"
    assert mac["mac_pressure"]["available_percent"] == 86
    assert mac["thermal_state"] == "nominal"
    assert mac["gpu"][0]["power_draw"] == 0.4
    assert mac["gpu"][0]["temperature"] is None
    (gpu,) = mac["gpu"]
    assert gpu["name"] == "Apple M6"
    assert gpu["working_set"] == 11_800
    assert [p["gpu_percent"] for p in mac["processes"]] == [2.4]
    others = [n for i, n in nodes.items() if i != mixed.id]
    assert others and all(n["mac_pressure"] is None for n in others)
    assert all(n["thermal_state"] is None for n in others)


def test_the_sweep_finds_a_simulated_mac_healthy(mixed):
    from spark_pulse.agent import diagnosis, doctor
    from spark_pulse.agent.doctor_checks import CheckContext, evaluate_reads
    from spark_pulse.mock.docker import MockDockerService

    ctx = CheckContext(system="darwin", now=time.time())
    checks = doctor.light_checks(ctx)
    service = MockDockerService()
    service.address = mixed.address
    request = doctor.light_request(checks)
    reads = diagnosis.reads_of(service.diagnose(request.to_pb()), request.checks)
    found = [evaluate_reads(c, reads[c.read], ctx, channel="agent") for c in checks]
    assert {f.check for f in found if f} >= {"unit", "memory-pressure", "sleep"}
    assert not [f for f in found if f and not f.ok]


def test_a_shipped_mac_helper_is_pushed_to_a_mac(monkeypatch):
    from spark_pulse.agent import bundle

    monkeypatch.setattr(
        bundle, "helper_digests", lambda: {"aarch64-apple-darwin": "a" * 64}
    )
    monkeypatch.setattr(agent_update, "_platform", lambda node: "darwin/arm64")
    target, packaged, _key = agent_update._packaged_helper(SimpleNamespace(id="m"))
    assert (target, packaged) == ("aarch64-apple-darwin", "a" * 64)
