"""Status, probe and list calls to a node are bounded by STATUS_PROBE_TIMEOUT.

The constant existed and nothing used it, so a node that had stopped answering
cost every one of those calls the 900 s default.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.operations import NodeOperations, stop_deadline
from spark_pulse.agent.sync_service import AgentNodeService
from spark_pulse.tools.node_service import LIST_PROBE_TIMEOUT, STATUS_PROBE_TIMEOUT


def _ops(outcome: pb.CommandResult) -> tuple[NodeOperations, AsyncMock]:
    hub = MagicMock()
    hub.new_command.side_effect = lambda **kw: pb.Command(command_id="c1")
    hub.call = AsyncMock(return_value=outcome)
    return NodeOperations(hub, "n1"), hub.call


async def test_a_container_status_read_carries_the_probe_timeout():
    ops, call = _ops(pb.CommandResult(command_id="c1", status=pb.ContainerStatus()))
    await ops.get_container_status("x")
    assert call.await_args.kwargs["timeout"] == STATUS_PROBE_TIMEOUT


async def test_a_listing_and_a_serve_probe_carry_it_too():
    ops, call = _ops(pb.CommandResult(command_id="c1", containers=pb.ContainerList()))
    await ops.list_managed_containers({})
    assert call.await_args.kwargs["timeout"] == LIST_PROBE_TIMEOUT

    ops, call = _ops(
        pb.CommandResult(command_id="c1", serve_probe=pb.ServeProcessProbe())
    )
    await ops.probe_serve_process("x", ["vllm"])
    assert call.await_args.kwargs["timeout"] == LIST_PROBE_TIMEOUT


async def test_the_reads_that_walk_something_are_given_longer_than_a_status():
    """A loaded node answers a listing in seconds, and must not look gone."""
    assert LIST_PROBE_TIMEOUT > STATUS_PROBE_TIMEOUT
    ops, call = _ops(pb.CommandResult(command_id="c1", images=pb.ImageList()))
    await ops.list_images()
    assert call.await_args.kwargs["timeout"] == LIST_PROBE_TIMEOUT
    ops, call = _ops(
        pb.CommandResult(command_id="c1", boolean=pb.BoolValue(value=True))
    )
    await ops.image_exists("x")
    assert call.await_args.kwargs["timeout"] == LIST_PROBE_TIMEOUT


async def test_a_stop_waits_for_its_own_budget_and_not_the_probe_limit():
    ops, call = _ops(
        pb.CommandResult(command_id="c1", boolean=pb.BoolValue(value=True))
    )
    await ops.stop_container("x", 2)
    assert call.await_args.kwargs["timeout"] == stop_deadline(2)
    assert stop_deadline(2) > STATUS_PROBE_TIMEOUT


def test_the_sync_bridge_waits_no_longer_than_the_probe_timeout(monkeypatch):
    service = AgentNodeService(MagicMock(), "n1", MagicMock())
    seen: list[float | None] = []

    def _run(coro, *, timeout=None):
        coro.close()
        seen.append(timeout)
        return {}

    monkeypatch.setattr(service, "_run", _run)
    monkeypatch.setattr(service, "ops", MagicMock())
    service.get_container_status("x")
    service.list_managed_containers()
    service.probe_serve_process("x", [])
    service.list_images()
    service.image_exists("x")
    assert seen == [STATUS_PROBE_TIMEOUT] + [LIST_PROBE_TIMEOUT] * 4


def test_the_sync_bridge_gives_a_confirming_read_the_longer_bound(monkeypatch):
    from spark_pulse.tools.node_service import CONFIRM_PROBE_TIMEOUT, confirming_reads

    service = AgentNodeService(MagicMock(), "n1", MagicMock())
    seen: list[float | None] = []

    def _run(coro, *, timeout=None):
        coro.close()
        seen.append(timeout)
        return {}

    monkeypatch.setattr(service, "_run", _run)
    ops = MagicMock()
    monkeypatch.setattr(service, "ops", ops)
    with confirming_reads():
        service.get_container_status("x")

    assert seen == [CONFIRM_PROBE_TIMEOUT]
    assert ops.get_container_status.call_args.args == ("x", CONFIRM_PROBE_TIMEOUT)
