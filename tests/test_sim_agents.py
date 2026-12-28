"""The simulated fleet's connected agents (mock/sim_agents.py).

A simulated install looks like a healthy one: every node enrolled and
connected with the version this build ships, ports reported, the doctor giving
results. Off by default under pytest (``SPARK_PULSE_SIM_AGENTS=0``), so every
other test sees what it always saw; these turn it on.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from spark_pulse import app as app_module
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.errors import UNKNOWN_OP, NodeOperationError
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry, profiles, sim_agents
from spark_pulse.version import __version__

#: The real function, taken before the suite's fixture replaces it.
_REAL_STATE_DIR = app_module.agent_state_dir


@pytest.fixture
def agents_on(monkeypatch):
    monkeypatch.setenv(sim_agents.ENV, "1")
    node_registry.reset()
    yield
    node_registry.reset()


def _nodes(client):
    return {n["name"]: n for n in client.get("/api/nodes").json()}


def test_they_are_off_unless_asked_under_pytest():
    assert not sim_agents.enabled()


def test_with_them_off_a_node_has_no_agent(monkeypatch):
    """The no-agent state is still a state the product has."""
    node_registry.reset()
    with TestClient(create_app()) as client:
        for node in _nodes(client).values():
            assert node["agent"]["enrolled"] is False


def test_the_default_fleet_is_two_connected_current_agents(agents_on):
    with TestClient(create_app()) as client:
        nodes = _nodes(client)
        assert set(nodes) == {"spark-01", "spark-02"}
        for node in nodes.values():
            agent = node["agent"]
            assert agent["enrolled"] and agent["connected"]
            assert agent["version"] == __version__ and agent["current"] is True
            assert node["state"] == "healthy"
        assert len({n["machine_id"] for n in nodes.values()}) == 2
        codes = {
            f["code"] for f in client.get("/api/nodes/diagnostics").json()["findings"]
        }
        assert "duplicate_machine_id" not in codes


def test_ports_and_fabric_are_reported(agents_on):
    with TestClient(create_app()) as client:
        fabric = client.get("/api/fabric").json()
        assert fabric["transport"] is True
        for node in fabric["nodes"]:
            assert node["reported"] is True
            assert [p["netdev"] for p in node["ports"]] == [
                "enp1s0f0np0",
                "enp1s0f1np1",
            ]
            assert all(p["is_up"] and p["cidr"] for p in node["ports"])
            assert node["errors"] == []


def test_the_doctor_gives_results_and_none_is_broken(agents_on):
    with TestClient(create_app()) as client:
        for node in client.get("/api/nodes").json():
            report = client.post(f"/api/nodes/{node['id']}/doctor").json()
            findings = report["findings"]
            assert len(findings) > 20
            assert [f for f in findings if f["status"] == "broken"] == []
            by_check = {f["check"]: f for f in findings}
            # A current agent is never "too old to ask the helper".
            assert not [f for f in findings if "older than" in f["detail"]]
            assert by_check["agent-connection"]["status"] == "ok"
            assert by_check["agent-version"]["status"] == "ok"
            assert by_check["fabric-mtu"]["status"] == "ok"
            assert by_check["fabric-peer"]["status"] == "ok"


def test_an_operation_it_does_not_simulate_reads_as_unavailable_not_as_a_fault(
    agents_on,
):
    with TestClient(create_app()) as client:
        runtime = agent_runtime.current()
        node_id = client.get("/api/nodes").json()[1]["id"]

        async def ask():
            return await runtime.hub.call(
                node_id, runtime.hub.new_command(list_images=pb.ListImages())
            )

        result = asyncio.run_coroutine_threadsafe(ask(), runtime.loop).result(10)
        assert result.WhichOneof("outcome") == "failure"
        assert result.failure.type == UNKNOWN_OP


def test_a_made_unreachable_node_stays_silent(agents_on):
    from spark_pulse.agent.errors import NodeUnreachable
    from spark_pulse.mock import node_service

    with TestClient(create_app()) as client:
        runtime = agent_runtime.current()
        spark_02 = client.get("/api/nodes").json()[1]
        node_service.unreachable.add(spark_02["address"])
        try:

            async def ask():
                return await runtime.hub.call(
                    spark_02["id"],
                    runtime.hub.new_command(get_helper_status=pb.GetHelperStatus()),
                    timeout=1.0,
                )

            with pytest.raises(NodeUnreachable):
                asyncio.run_coroutine_threadsafe(ask(), runtime.loop).result(10)
        finally:
            node_service.unreachable.discard(spark_02["address"])


def test_a_profile_without_the_helper_is_reported_as_the_profile_says(
    agents_on, monkeypatch
):
    monkeypatch.setenv("SPARK_PULSE_SIM_PROFILE", "spark-without-helper")
    with TestClient(create_app()) as client:
        runtime = agent_runtime.current()
        node_id = client.get("/api/nodes").json()[0]["id"]

        async def ask():
            return await runtime.hub.call(
                node_id, runtime.hub.new_command(get_helper_status=pb.GetHelperStatus())
            )

        status = asyncio.run_coroutine_threadsafe(ask(), runtime.loop).result(10)
        units = status.helper_status.units
        assert units and {u.state for u in units} == {pb.UnitStatus.ABSENT}


def test_a_stopped_set_of_agents_leaves_the_control_nodes_helper_as_it_was(
    agents_on,
):
    """The control node's service is one object for the whole process: the
    absent units marked for a profile without a helper must not outlive the
    app, or the next test's node answers as if it had no helper."""
    from spark_pulse.mock import docker as mock_docker

    service = mock_docker._get_service()
    before = dict(service.helper_overrides)
    with TestClient(create_app()) as client:
        client.get("/api/nodes")
        assert service.helper_overrides  # marked while the agents run
    assert service.helper_overrides == before


@pytest.mark.parametrize("fleet", ["control-only", "mixed-mac"])
def test_the_other_fleets_keep_their_meaning(agents_on, monkeypatch, fleet):
    monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", fleet)
    node_registry.reset()
    expected = {r[0]: r for r in profiles.FLEETS[fleet]}
    with TestClient(create_app()) as client:
        nodes = _nodes(client)
        assert set(nodes) == set(expected)
        for name, node in nodes.items():
            assert node["agent"]["connected"], name
        if fleet == "control-only":
            assert nodes["control-01"]["schedulable"] is False
        else:
            assert nodes["mac-mini"]["platform"].startswith("darwin/")


def test_the_duplicate_id_fleet_still_shares_one_machine_id(agents_on, monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_SIM_FLEET", "duplicate-id")
    node_registry.reset()
    with TestClient(create_app()) as client:
        ids = {n["machine_id"] for n in _nodes(client).values()}
        assert len(ids) == 1
        codes = {
            f["code"] for f in client.get("/api/nodes/diagnostics").json()["findings"]
        }
        assert "duplicate_machine_id" in codes


def test_it_refuses_to_run_outside_simulation(monkeypatch):
    import spark_pulse.tools as tools_pkg

    monkeypatch.setattr(tools_pkg, "_sim_mode", False)
    assert sim_agents.enabled() is False
    with pytest.raises(RuntimeError, match="only in simulation"):
        asyncio.run(sim_agents.start(object(), "/nowhere"))


def test_nothing_is_left_for_a_real_start_to_read(agents_on, monkeypatch, tmp_path):
    """The CA and every identity go to a temporary directory, and the ledger
    rows are removed on the way out."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(app_module, "agent_state_dir", _REAL_STATE_DIR)
    state = app_module.agent_state_dir()
    assert not str(state).startswith(str(tmp_path))
    assert state.name.startswith("spark-pulse-sim-") or "spark-pulse-sim-" in str(state)
    with TestClient(create_app()) as client:
        runtime = agent_runtime.current()
        ids = [n["id"] for n in client.get("/api/nodes").json()]
        assert all(runtime.server.ledger.get(i) is not None for i in ids)
    assert not (tmp_path / ".config" / "spark-pulse" / "agent").exists()
    assert not list(tmp_path.rglob("enrollment.json"))
    assert all(runtime.server.ledger.get(i) is None for i in ids)


def test_a_failed_start_does_not_stop_the_app(agents_on, monkeypatch):
    async def boom(*_a, **_k):
        raise RuntimeError("no")

    monkeypatch.setattr(sim_agents, "start", boom)
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        assert all(not n["agent"]["enrolled"] for n in client.get("/api/nodes").json())


def test_an_error_from_the_node_model_is_a_definite_failure(agents_on):
    """A node that answers with an error is reachable: the failure is the
    node's own, typed as the agent types it."""
    with TestClient(create_app()) as client:
        runtime = agent_runtime.current()
        node_id = client.get("/api/nodes").json()[1]["id"]

        async def ask():
            return await runtime.hub.call(
                node_id,
                runtime.hub.new_command(
                    invoke_helper=pb.InvokeHelper(unit=99, request=b"")
                ),
            )

        result = asyncio.run_coroutine_threadsafe(ask(), runtime.loop).result(10)
        assert result.WhichOneof("outcome") == "failure"
        assert result.failure.type
        assert NodeOperationError  # the type callers re-raise it as


# ── What a simulated run leaves behind, and where it refuses to run ──────────


def test_the_state_directory_of_a_dead_process_is_swept_and_a_live_ones_is_not(
    monkeypatch, tmp_path
):
    import os

    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    dead = tmp_path / "spark-pulse-sim-999999999-abc"
    live = tmp_path / f"spark-pulse-sim-{os.getpid()}-xyz"
    other = tmp_path / "spark-pulse-sim-notapid"
    for d in (dead, live, other):
        d.mkdir()
    app_module._sweep_simulation_state_dirs()
    assert not dead.exists() and live.exists() and other.exists()


def test_the_state_directory_is_made_named_for_the_process_and_removed(
    monkeypatch, tmp_path
):
    import os
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(app_module, "_SIM_STATE_DIR", None)
    made = app_module._simulation_state_dir()
    assert made.parent == tmp_path and f"-{os.getpid()}-" in made.name
    assert app_module._simulation_state_dir() == made
    app_module.remove_simulation_state_dir()
    assert not made.exists()


def test_a_stopped_app_leaves_no_state_directory(agents_on, monkeypatch, tmp_path):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(app_module, "_SIM_STATE_DIR", None)
    monkeypatch.setattr(app_module, "agent_state_dir", _REAL_STATE_DIR)
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        assert list(tmp_path.glob("spark-pulse-sim-*"))
    assert not list(tmp_path.glob("spark-pulse-sim-*"))


def test_a_server_stopped_by_sigterm_leaves_no_state_directory(tmp_path):
    import os
    import signal
    import socket
    import subprocess
    import sys
    import time
    import urllib.request

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    home = tmp_path / "home"
    home.mkdir()
    temp = tmp_path / "tmp"
    temp.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "TMPDIR": str(temp),
        "SPARK_PULSE_SIM_AGENTS": "1",
        "SPARK_PULSE_DATABASE_URL": f"sqlite:///{tmp_path}/s.db",
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "spark_pulse.app:app", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(300):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
                break
            except OSError:
                time.sleep(0.5)
        else:
            pytest.fail("the server never answered")
        assert list(temp.glob("spark-pulse-sim-*"))
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=30)
    finally:
        if server.poll() is None:
            server.kill()
    assert not list(temp.glob("spark-pulse-sim-*"))
    assert not (home / ".config" / "spark-pulse" / "agent").exists()


def test_simulation_will_not_start_on_a_postgresql_database(monkeypatch):
    from spark_pulse import db

    monkeypatch.setattr(db, "database_url", lambda: "postgresql://u@db/spark")
    monkeypatch.delenv(app_module.SIM_ALLOW_DATABASE_ENV, raising=False)
    with pytest.raises(RuntimeError, match="real cluster's CA"):
        app_module.refuse_simulation_on_a_shared_database()
    monkeypatch.setenv(app_module.SIM_ALLOW_DATABASE_ENV, "1")
    app_module.refuse_simulation_on_a_shared_database()


def test_simulation_on_sqlite_is_not_refused(monkeypatch):
    from spark_pulse import db

    # Named here: CI runs this suite on PostgreSQL as well.
    monkeypatch.setattr(db, "database_url", lambda: "sqlite:////tmp/spark-pulse.db")
    monkeypatch.delenv(app_module.SIM_ALLOW_DATABASE_ENV, raising=False)
    app_module.refuse_simulation_on_a_shared_database()
