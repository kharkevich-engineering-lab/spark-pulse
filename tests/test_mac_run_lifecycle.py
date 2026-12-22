"""A run on a Mac is read, judged and stopped by the lifecycle every run has (#524)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.mock import profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools.backends.docker import lifecycle, state
from spark_pulse.tools.backends.native.service import MacRunService
from spark_pulse.tools.docker import ContainerMetadata

MAC = "10.9.0.7"
RUN = "spark-pulse-d1-r0-g1"
SHA = "a" * 64


@pytest.fixture
def mac(monkeypatch):
    """A registered Mac with one engine running, as a start will leave it."""
    real = profiles.profile_for
    monkeypatch.setattr(
        profiles,
        "profile_for",
        lambda address: profiles.MAC_MINI_M6 if address == MAC else real(address),
    )
    node = tools.node_registry.add_node(name="mini", address=MAC)
    known = tools.node_facts.facts_for
    monkeypatch.setattr(
        tools.node_facts,
        "facts_for",
        lambda node_id: (
            SimpleNamespace(platform="darwin/arm64")
            if node_id == node.id
            else known(node_id)
        ),
    )
    service = MockDockerService()
    service.address = MAC
    monkeypatch.setattr(
        tools.node_service.NodeServices,
        "for_address",
        lambda self, address, **_kw: service,
    )
    engine = service.fetch_artifact(
        "llama-cpp", "https://example.invalid/e.tar.gz", SHA, 7, "llama/llama-server"
    )
    service.run_native(
        RUN,
        [engine.path],
        {},
        ContainerMetadata(deployment="d1", recipe="r", image="llama-cpp", generation=1),
    )
    return service


@pytest.fixture
def ready_run(mac):
    record = {
        "id": "d1",
        "recipe_id": "r",
        "name": "r",
        "runtime": state.RUNTIME_NAME,
        "status": "running",
        "ready_at": state._now(),
        "created_at": state._now(),
        "container_name": RUN,
        "nodes": [MAC],
        "ranks": [
            {
                "rank": 0,
                "node": MAC,
                "container_name": RUN,
                "is_head": True,
                "serve_patterns": ["llama-server"],
            }
        ],
        "orphans": [],
    }
    with tools.deployment_records.transaction():
        state._save_records([*state._load_records(), record])
    return record


def test_only_a_mac_is_asked_about_launchd_jobs(mac):
    services = state.rank_services()
    assert isinstance(services(MAC), MacRunService)
    assert not isinstance(services("10.9.0.9"), MacRunService)
    # What is not about a run is the node's own answer.
    assert services(MAC).get_artifact == mac.get_artifact


def test_a_run_is_read_and_stopped(mac, ready_run):
    live = lifecycle.status("d1")
    assert live["container"]["running"] is True
    assert live["status"] == "running"
    assert "started" in lifecycle.get_logs("d1")

    stopped = lifecycle.stop_deployment("d1")
    assert stopped["status"] == "stopped"
    assert stopped["orphans"] == []
    assert mac.native_runs == {}
    # The job is gone and its output was kept.
    assert "started" in lifecycle.get_logs("d1")


def test_a_running_engine_is_alive(mac, ready_run):
    assert lifecycle.check_liveness("d1")["verdict"] == lifecycle.ALIVE


def test_a_killed_engine_ends_the_run_and_says_memory(mac, ready_run):
    mac.end_native(RUN, signal=9)
    verdict = lifecycle.check_liveness("d1")
    assert verdict["verdict"] == lifecycle.DEAD
    assert "memory ran out" in verdict["reason"]
    assert state.get_deployment("d1")["status"] == "error"
    assert mac.native_runs == {}


def test_an_engine_that_exits_by_itself_is_not_called_a_memory_kill(mac, ready_run):
    mac.end_native(RUN, code=1)
    verdict = lifecycle.check_liveness("d1")
    assert verdict["verdict"] == lifecycle.DEAD
    assert "memory ran out" not in verdict["reason"]


def test_an_unread_job_is_not_a_dead_one():
    service = MacRunService(
        SimpleNamespace(
            get_native_status=lambda _n: {"status": "unknown", "running": False}
        )
    )
    assert service.probe_serve_process(RUN, []).answered is False
