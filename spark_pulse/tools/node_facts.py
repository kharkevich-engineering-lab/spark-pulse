"""What a node's agent last told the control plane about its machine.

One place that answers it, so simulation can answer it too (#174): every
reader used to reach into the agent hub itself, and simulation has no agent
connections, so the platform, the container runtime and the CDI devices a
node reports were never present there — every simulated node read as an agent
too old to say, and the paths keyed on them never ran.

The control node's agent is enrolled under an id of its own
(``runtime.control_node_id``) rather than the registry's, so the registry id
of the control node is translated here, once, rather than by each caller.
"""

from __future__ import annotations

from typing import Any, Iterable

__all__ = [
    "facts_for",
    "facts_age",
    "enrolled_platform",
    "platform_of",
    "is_mac",
    "facts_are_mac",
    "without_macs",
]


def facts_are_mac(facts: Any | None) -> bool:
    """Whether these facts are a Mac's. Pure; unknown facts are not."""
    return str(getattr(facts, "platform", "") or "").startswith("darwin/")


def enrolled_platform(node_id: str) -> str:
    """The platform the node reported when it enrolled, from the ledger.

    A node does not change its operating system and keep its identity (a
    reimage is refused), so this holds while it is offline. Empty for a node
    that enrolled before agents reported one.
    """
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    ledger = getattr(getattr(current, "server", None), "ledger", None)
    if ledger is None or not node_id:
        return ""
    entry = ledger.get(node_id)
    if entry is None and getattr(current, "control_node_id", ""):
        from spark_pulse import tools

        node = tools.node_registry.get_node(node_id)
        if node is not None and node.is_control_plane:
            entry = ledger.get(current.control_node_id)
    summary = getattr(entry, "summary", None) or {}
    return str(summary.get("platform") or "")


def platform_of(node_id: str) -> str:
    """``linux/arm64``, ``darwin/arm64``: what the node says, else what it said
    when it enrolled. Empty when neither is known."""
    facts = facts_for(node_id)
    return str(getattr(facts, "platform", "") or "") or enrolled_platform(node_id)


def is_mac(node_id: str) -> bool:
    """Whether the node is a Mac, connected or not.

    A Mac has no container daemon, ConnectX fabric or privileged helper, so
    whatever plans one of those asks this first. Unknown is not a Mac.
    """
    return platform_of(node_id).startswith("darwin/")


def without_macs(nodes: Iterable[Any]) -> list[Any]:
    """The nodes a container can run on."""
    return [n for n in nodes if not is_mac(n.id)]


def facts_for(node_id: str) -> Any | None:
    """The ``NodeFacts`` the node's agent last sent, or ``None`` if not connected."""
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    if current is None or not node_id:
        return None
    connection = current.hub.get(node_id)
    if connection is None and current.control_node_id:
        from spark_pulse import tools

        node = tools.node_registry.get_node(node_id)
        if node is not None and node.is_control_plane:
            connection = current.hub.get(current.control_node_id)
    return connection.facts if connection is not None else None


def facts_age(node_id: str) -> float:
    """Seconds since the control plane received the node's facts, by its own clock.

    ``0.0`` when there is no connection to measure from (simulation, or no
    agent): the reading then carries no age of its own to add to.
    """
    import time

    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    if current is None or not node_id:
        return 0.0
    connection = current.hub.get(node_id)
    if connection is None and current.control_node_id:
        from spark_pulse import tools

        node = tools.node_registry.get_node(node_id)
        if node is not None and node.is_control_plane:
            connection = current.hub.get(current.control_node_id)
    if connection is None:
        return 0.0
    return max(0.0, time.monotonic() - connection.facts_at)
