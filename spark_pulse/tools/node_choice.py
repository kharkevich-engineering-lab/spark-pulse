"""Which node an unnamed run takes when the control node may not be used (#277).

Kept out of :mod:`spark_pulse.tools.intent`, which says what a run *is* and
imports nothing about where things are occupied; this reads placement's
occupancy rule and the nodes' free memory.
"""

from __future__ import annotations

from typing import Any

from spark_pulse import tools
from spark_pulse.tools import placement


def default_node(candidates: list[Any]) -> tuple[Any, str]:
    """The node an unnamed run takes when the control node may not be used.

    Deterministic: a node no run of ours occupies (the rule the ports and the
    memory budget share) before one that is busy, then the most free memory
    where the node says, then the lowest node id. Returns the node and why.
    """
    if len(candidates) == 1:
        return candidates[0], "the only schedulable node"
    try:
        busy = placement.occupied_by_others()
    except Exception:  # noqa: BLE001 — unknown occupancy ranks every node alike
        busy = set()
    free = [n for n in candidates if placement._node_key(n.address) not in busy]
    pool = free or candidates

    def free_bytes(node: Any) -> int:
        try:
            memory = tools.node_stats.node_memory(
                tools.node_service.NodeServices()(node.address)
            )
            return int(memory.free_bytes or 0)
        except Exception:  # noqa: BLE001 — an unanswered node ranks last
            return 0

    ranked = sorted(pool, key=lambda n: (-free_bytes(n), n.id))
    chosen = ranked[0]
    if not free:
        return chosen, "every schedulable node is busy; the one with most free memory"
    if len(pool) == 1:
        return chosen, "the only schedulable node no run of ours occupies"
    return chosen, "no run of ours occupies it, and it has the most free memory"
