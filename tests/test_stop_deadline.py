"""A container stop has a deadline of its own, derived from what the agent does."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from spark_pulse.agent import operations
from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason
from spark_pulse.agent.operations import GPU_SETTLE_SECONDS, stop_deadline

ROOT = Path(__file__).resolve().parent.parent


def test_the_gpu_settle_allowance_is_the_agents_longest():
    text = (ROOT / "agent/src/executor/gpu_settle.rs").read_text()
    match = re.search(r"const LONGEST: Duration = Duration::from_secs\((\d+)\)", text)
    assert match
    assert GPU_SETTLE_SECONDS == float(match.group(1))


def test_the_deadline_is_the_grace_plus_what_the_agent_does_around_it():
    base = (
        operations.STOP_READ_SECONDS
        + operations.STOP_REMOVE_SECONDS
        + operations.GPU_SETTLE_SECONDS
    )
    assert stop_deadline(2) == 2 + base
    assert stop_deadline(None) == 30 + base  # the agent's own default grace
    assert stop_deadline(2) < 100  # nowhere near the hub's 900 s


class _Hub:
    def __init__(self, error=None):
        self.timeouts: list[float] = []
        self.error = error

    def new_command(self, **fields):
        return object()

    async def call(self, node_id, command, timeout=None, progress=None):
        self.timeouts.append(timeout)
        if self.error:
            raise self.error
        raise AssertionError("not reached in this test")


async def test_the_stop_is_sent_with_that_deadline_not_the_default():
    hub = _Hub(NodeUnreachable("n1", UnreachableReason.TIMED_OUT))
    ops = operations.NodeOperations(hub, "n1")
    with pytest.raises(NodeUnreachable):
        await ops.stop_container("c", 2)
    assert hub.timeouts == [stop_deadline(2)]


async def test_a_timeout_is_unreachable_never_stopped():
    hub = _Hub(NodeUnreachable("n1", UnreachableReason.TIMED_OUT))
    ops = operations.NodeOperations(hub, "n1")
    with pytest.raises(NodeUnreachable) as raised:
        await ops.stop_container("c", 2)
    assert raised.value.reason is UnreachableReason.TIMED_OUT


def test_a_rank_whose_stop_timed_out_is_an_orphan_not_a_stopped_rank():
    import spark_pulse.tools.backends.docker.lifecycle as lifecycle

    class Slow:
        def get_logs(self, name, tail=200):
            return ""

        def stop_container(self, name, timeout=30):
            raise NodeUnreachable("n1", UnreachableReason.TIMED_OUT)

        def get_container_status(self, name):
            raise AssertionError("a stop that timed out is not confirmed by asking")

    entry = {"container_name": "rank-0", "node": "n1"}
    orphan = lifecycle._teardown_entry(Slow(), entry)
    assert orphan is not None
    assert "did not finish in time" in str(orphan)
    assert "could not be reached" not in str(orphan)
