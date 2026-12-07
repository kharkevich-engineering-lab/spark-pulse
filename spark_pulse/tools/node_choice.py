"""Which node an unnamed run takes when the control node may not be used (#277).

Kept out of :mod:`spark_pulse.tools.intent`, which says what a run *is* and
imports nothing about where things are occupied; this reads placement's
occupancy rule. It reads records only and asks no node anything, so the
preview, the pre-flight and the create all reach the same answer.
"""

from __future__ import annotations

from typing import Any

from spark_pulse.tools import placement


def default_node(candidates: list[Any]) -> tuple[Any, str]:
    """The node an unnamed run takes, and why. ``candidates`` is non-empty.

    A node no run of ours occupies (the rule the ports and the memory budget
    share) before a busy one, then the lowest node id.
    """
    if len(candidates) == 1:
        return candidates[0], "the only schedulable node"
    try:
        busy = placement.occupied_by_others()
    except Exception:  # noqa: BLE001 — unknown occupancy ranks every node alike
        busy = set()
    free = [n for n in candidates if placement._node_key(n.address) not in busy]
    chosen = min(free or candidates, key=lambda n: n.id)
    if not free:
        return chosen, "every schedulable node is busy; the lowest node id"
    return chosen, "no run of ours occupies it; the lowest node id of those"
