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
from spark_pulse.tools.runtime_errors import NativeRuntimeError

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


def test_every_run_of_a_mac_is_listed_by_the_label_alone(mac):
    found = state.rank_services()(MAC).list_managed_containers(
        {"spark-pulse.deployment": ""}
    )
    assert [run.name for run in found] == [RUN]


def test_a_run_that_is_gone_is_said_in_the_words_the_lifecycle_knows(mac):
    service = state.rank_services()(MAC)
    assert service.get_logs("nobody").startswith("Container 'nobody' not found")
    assert lifecycle._final_logs(service, "nobody") == ""


def test_a_job_that_will_not_stop_is_kept_as_an_orphan(mac, ready_run, monkeypatch):
    monkeypatch.setattr(mac, "stop_native", lambda _name: False)
    monkeypatch.setattr(state, "CONFIRM_GONE_TIMEOUT", 0)
    stopped = lifecycle.stop_deployment("d1")
    assert [orphan["container_name"] for orphan in stopped["orphans"]] == [RUN]


def _plan():
    rank = SimpleNamespace(
        rank=0, node=MAC, command="x", container=SimpleNamespace(name=RUN)
    )
    return SimpleNamespace(
        deployment_id="d1",
        rank_plans=[rank],
        readiness_url="http://mini:1/health",
        served_model="",
        artifact={"entry": "llama-server"},
    )


def test_an_engine_not_up_yet_has_not_exited(mac, monkeypatch):
    """launchd answers a start before the engine runs."""
    states = iter(["created", "unknown", "running"])
    seen = []

    def status(_name):
        seen.append(next(states))
        return {"status": seen[-1], "running": seen[-1] == "running", "state": {}}

    monkeypatch.setattr(mac, "get_native_status", status)
    monkeypatch.setattr(
        lifecycle, "probe_ready", lambda *_a, **_kw: seen[-1] == "running"
    )
    lifecycle._wait_ready(state.rank_services(), _plan(), timeout=5, interval=0)
    assert seen == ["created", "unknown", "running"]


@pytest.mark.parametrize(
    "recorded, said, shown",
    [
        ("starting", "created", "starting"),
        ("starting", "unknown", "starting"),
        ("running", "unknown", "running"),
        # It ran once, so it is not on its way up.
        ("running", "created", "stopped"),
        ("running", "exited", "stopped"),
    ],
)
def test_a_node_that_did_not_say_has_not_stopped_the_run(recorded, said, shown):
    container = {"status": said, "running": False}
    assert lifecycle._derive_status({"status": recorded}, container, False) == shown


def test_a_container_still_created_has_failed(mac, monkeypatch):
    """Docker started it before the wait, so it is not about to come up."""
    monkeypatch.setattr(
        mac,
        "get_native_status",
        lambda _name: {"status": "created", "running": False, "state": {}},
    )
    plan = _plan()
    plan.artifact = None
    monkeypatch.setattr(lifecycle, "probe_ready", lambda *_a, **_kw: False)
    with pytest.raises(NativeRuntimeError, match="exited before"):
        lifecycle._wait_ready(state.rank_services(), plan, timeout=5, interval=0)


def test_an_engine_killed_while_starting_says_memory(mac):
    mac.end_native(RUN, signal=9)
    with pytest.raises(NativeRuntimeError, match="memory ran out"):
        lifecycle._wait_ready(state.rank_services(), _plan(), timeout=5, interval=0)
