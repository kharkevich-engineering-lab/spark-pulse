"""``CompactMemory.skip_compaction`` is not sent to an agent that ignores it."""

from __future__ import annotations

from types import SimpleNamespace

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.operations import CAP_COMPACT_MEMORY_SKIP, NodeOperations


class Hub:
    def __init__(self, capabilities):
        self.sent = []
        self._connection = (
            None
            if capabilities is None
            else SimpleNamespace(facts=SimpleNamespace(capabilities=capabilities))
        )

    def get(self, node_id):
        return self._connection

    def new_command(self, **kwargs):
        return pb.Command(**kwargs)

    async def call(self, node_id, command, timeout=None, progress=None):
        self.sent.append(command)
        return pb.CommandResult(memory_compaction=pb.MemoryCompaction(compacted=True))


async def test_an_agent_without_the_capability_is_not_asked_to_skip_compaction():
    hub = Hub(["probe_serve_process"])
    result = await NodeOperations(hub, "n1").compact_memory(True, compact=False)
    assert hub.sent == []
    assert result.via == "none" and not result.compacted
    assert "update the agent" in result.detail


async def test_an_agent_with_it_is_asked():
    hub = Hub(["probe_serve_process", CAP_COMPACT_MEMORY_SKIP])
    await NodeOperations(hub, "n1").compact_memory(True, compact=False)
    assert hub.sent and hub.sent[0].compact_memory.skip_compaction


async def test_compacting_needs_no_capability():
    hub = Hub([])
    await NodeOperations(hub, "n1").compact_memory(True, compact=True)
    assert hub.sent


async def test_facts_that_arrived_empty_are_an_agent_that_lists_nothing():
    # Received, and listing no capabilities: an older agent, not an unknown one.
    hub = Hub([])
    hub._connection = SimpleNamespace(facts=pb.NodeFacts(), facts_received=True)
    result = await NodeOperations(hub, "n1").compact_memory(True, compact=False)
    assert hub.sent == [] and "update the agent" in result.detail
