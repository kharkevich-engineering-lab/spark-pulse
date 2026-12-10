"""Topology scenarios that need a real Rust agent or PgBouncer (#444).

The cases #438 could not run without the agent binary: an agent restarting
beside a leader that has been deposed but still serves, a failover in the
middle of a deploy, a ``NotLeader`` redirect built from a real lease row, and
the lease and the single-use code through PgBouncer in transaction mode. They
run in the ``topology-integration`` CI job, which builds the agent and starts
PostgreSQL and PgBouncer; the PgBouncer cases skip when
``SPARK_PULSE_PGBOUNCER_URL`` is unset (the job leaves it unset when the
service never answered).

The ``postgres`` marker and the skip without PostgreSQL come from this
directory's conftest.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
from pathlib import Path

import pytest

from spark_pulse import db, oauth_store
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.hub import AgentHub
from spark_pulse.agent.server import ControlPlaneServer
from spark_pulse.tools import deployment_records, leadership
from spark_pulse.tools.leadership import Leadership, NotLeader

HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    """A sibling test module by path: ``tests`` is not a package."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_interop = _load("_topology_interop", HERE.parent / "test_agent_rust_interop.py")
_topology = _load("_topology_cases", HERE / "test_topology.py")

rust_agent = _interop.rust_agent
_endpoints_on_disk = _interop._endpoints_on_disk
_run_listed = _interop._run_listed
_wait_for = _interop._wait_for
enroll_with_rust = _interop.enroll_with_rust
expire = _topology.expire
lease = _topology.lease
stored = _topology.stored


async def replica_server(server, tmp_path, name, epoch, leader_check=None):
    """Another control plane under the same CA and ledger, at ``epoch``."""
    other = ControlPlaneServer(
        ca=server.ca,
        ledger=server.ledger,
        directory=tmp_path / name,
        host="127.0.0.1",
        session_port=0,
        enrollment_port=0,
        hub=AgentHub(cluster_id=server.ca.cluster_id, epoch=epoch),
        leader_check=leader_check,
    )
    await other.start()
    return other


async def enrolled(binary, server, tmp_path):
    result = await enroll_with_rust(binary, server, tmp_path)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip(), tmp_path / "identity"


async def stop(process):
    process.terminate()
    await process.wait()


async def test_an_agent_restarting_beside_a_zombie_leader_ends_on_the_live_one(
    rust_agent, agent_server, tmp_path, ha_env
):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    expire()
    b.tick()
    assert b.is_leader() and (a.term, b.term) == (1, 2)
    # The deposed leader's process is still up, still serving a low epoch; the
    # live control plane (the fixture) is at a higher one.
    zombie = await replica_server(agent_server, tmp_path, "zombie", 1)
    node_id, directory = await enrolled(rust_agent, agent_server, tmp_path)
    live = agent_server.session_target()
    try:
        process = await _run_listed(rust_agent, live, directory)
        try:
            assert await _wait_for(lambda: agent_server.hub.is_connected(node_id))
        finally:
            await stop(process)
        # The agent has now obeyed the live epoch. Restarted with the zombie
        # listed first, it must end on the live leader and never attach to the
        # zombie.
        both = f"{zombie.session_target()},{live}"
        process = await _run_listed(rust_agent, both, directory)
        try:
            assert await _wait_for(lambda: agent_server.hub.is_connected(node_id))
            assert not zombie.hub.is_connected(node_id)
            assert process.returncode is None
        finally:
            await stop(process)
    finally:
        await zombie.stop(grace=0)


async def test_a_failover_in_the_middle_of_a_deploy_fences_the_old_leader(
    rust_agent, agent_server, tmp_path, ha_env
):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    leadership.install(a)
    node_id, directory = await enrolled(rust_agent, agent_server, tmp_path)
    process = None
    try:
        deployment_records.upsert({"id": "run-1", "status": "pulling"})
        expire()
        b.tick()
        assert b.is_leader() and b.term == 2
        process = await _run_listed(
            rust_agent, agent_server.session_target(), directory
        )
        assert await _wait_for(lambda: agent_server.hub.is_connected(node_id))

        # The deposed leader's write to the run is refused...
        with pytest.raises(NotLeader):
            deployment_records.update("run-1", note="late")
        # ...and so is a command it had in flight, by the agent itself.
        late = await agent_server.hub.call(
            node_id,
            pb.Command(command_id="late", epoch=0, get_facts=pb.GetFacts()),
            timeout=20,
        )
        assert late.failure.type == "StaleEpochError"

        # The new leader finishes the run's bookkeeping and commands the node.
        leadership.install(b)
        deployment_records.update("run-1", note="finished by b")
        assert deployment_records.get("run-1")["note"] == "finished by b"
        now = await agent_server.hub.call(
            node_id,
            pb.Command(
                command_id="now",
                epoch=agent_server.hub.epoch,
                get_facts=pb.GetFacts(),
            ),
            timeout=20,
        )
        assert now.WhichOneof("outcome") != "failure"
    finally:
        leadership.install(None)
        if process is not None:
            await stop(process)


async def test_a_standby_answering_from_the_lease_row_redirects_a_real_agent(
    rust_agent, agent_server, tmp_path, ha_env
):
    # Loopback names, so the redirect can actually be dialled.
    def contender(holder: str) -> Leadership:
        return Leadership(
            holder=holder,
            url="https://127.0.0.1",
            ha=True,
            background_gain=False,
        )

    a, b = contender("a:1:aa"), contender("b:2:bb")
    a.set_agent_port(agent_server.session_port)
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()
    held: list[ControlPlaneServer] = []
    standby = await replica_server(
        agent_server,
        tmp_path,
        "standby",
        1,
        leader_check=b.leader_check(lambda: held[0].session_port),
    )
    held.append(standby)
    node_id, directory = await enrolled(rust_agent, agent_server, tmp_path)
    process = await _run_listed(rust_agent, standby.session_target(), directory)
    try:
        assert await _wait_for(lambda: agent_server.hub.is_connected(node_id))
        assert not standby.hub.is_connected(node_id)
        leader = agent_server.session_target()
        assert leader in await _endpoints_on_disk(directory, leader)
    finally:
        await stop(process)
        await standby.stop(grace=0)


@pytest.fixture
def through_pgbouncer(monkeypatch, ha_env):
    url = os.environ.get("SPARK_PULSE_PGBOUNCER_URL")
    if not url:
        pytest.skip("needs SPARK_PULSE_PGBOUNCER_URL (PgBouncer, transaction mode)")
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", url)
    db.configure(url)
    yield url
    db.dispose()


def test_the_lease_and_the_fence_hold_through_pgbouncer_in_transaction_mode(
    through_pgbouncer,
):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()
    a.tick()
    assert stored().term == 1
    leadership.install(a)
    try:
        deployment_records.upsert({"id": "run-1", "status": "stopped"})
        expire()
        b.tick()
        assert b.is_leader() and b.term == 2
        with pytest.raises(NotLeader):
            deployment_records.update("run-1", note="late")
        leadership.install(b)
        deployment_records.update("run-1", note="new leader")
    finally:
        leadership.install(None)


def test_an_authorisation_code_is_redeemed_once_through_pgbouncer(through_pgbouncer):
    for round_ in range(10):
        code = oauth_store.issue_code(
            client_id="c1",
            redirect_uri="http://127.0.0.1/cb",
            code_challenge="x",
            scope="mcp",
            resource="https://r.example/mcp",
            user={"sub": "alice"},
        )
        outcomes: list[object] = []
        errors: list[BaseException] = []
        start = threading.Barrier(2)

        def redeem() -> None:
            start.wait()
            try:
                outcomes.append(oauth_store.redeem_code(code))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=redeem) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == [], round_
        assert len([o for o in outcomes if isinstance(o, dict)]) == 1, round_
