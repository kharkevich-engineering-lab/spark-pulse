"""``SetMemoryGuard`` is a typed command of its own, not a field of the stats read."""

from __future__ import annotations

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.operations import NodeOperations


class Hub:
    def __init__(self):
        self.sent = []

    def new_command(self, **kwargs):
        return pb.Command(**kwargs)

    async def call(self, node_id, command, timeout=None, progress=None):
        self.sent.append(command)
        return pb.CommandResult(
            memory_guard=pb.MemoryGuard(
                mode=command.set_memory_guard.mode, state="watching", locked=True
            )
        )


async def test_the_mode_travels_in_its_own_command_and_the_answer_is_the_guard():
    hub = Hub()
    answer = await NodeOperations(hub, "n1").set_memory_guard("off")
    assert hub.sent[0].WhichOneof("op") == "set_memory_guard"
    assert hub.sent[0].set_memory_guard.mode == "off"
    assert (answer.mode, answer.locked) == ("off", True)


async def test_the_stats_read_carries_no_mode():
    hub = Hub()
    command = hub.new_command(get_node_stats=pb.GetNodeStats(include=["memory_guard"]))
    assert not hasattr(command.get_node_stats, "memory_guard_mode")
