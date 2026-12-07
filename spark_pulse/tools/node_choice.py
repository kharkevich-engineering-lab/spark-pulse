"""Which nodes an unnamed run takes when the control node may not be used (#277).

Kept out of :mod:`spark_pulse.tools.intent`, which says what a run *is*. It
reads nothing but the registry's own records, so the preview, the pre-flight
and the create reach the same answer however the fleet is busy in between, and
it imports nothing about execution.
"""

from __future__ import annotations

from typing import Any


def default_nodes(candidates: list[Any], count: int = 1) -> list[Any]:
    """The ``count`` lowest-id nodes of ``candidates``, in id order."""
    return sorted(candidates, key=lambda n: n.id)[: max(1, count)]


def default_placement(schedulable: list[Any], count: int = 1) -> list[Any]:
    """The nodes an unnamed run lands on, from the registry's schedulable ones.

    The one rule, shared by the planner (``intent._apply_schedulable``) and the
    platform check (``recipe_fit.platforms_of``): only a node with an address
    can be dialled, and of those the lowest ids win.
    """
    return default_nodes([n for n in schedulable if n.address], count)
