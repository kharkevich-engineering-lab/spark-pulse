"""Where a model download runs (#287).

Until now a download ran on the machine the control plane runs on and was
replicated outwards. A control plane with no GPU or disk, and nodes joined
without SSH, cannot work that way, so the download can run on a node, through
its own agent. This module is the one decision: *which machine*.

``models.download_on`` is ``control`` (the default), ``auto`` or ``node:<id>``,
and a request may name a node of its own. ``auto`` is three steps, in order:

1. **The control node**, when it has an agent and room for the model. This is
   today's flow byte for byte, so a colocated install changes nothing.
2. **The deploy's rank-0 node** (the deploy-driven path through
   ``scheduled_deploys``): the bytes end up there anyway.
3. **The node with the most free disk** whose outbound reachability to the Hub
   is ``reachable`` (#295). ``unknown`` is not chosen: a node that might not
   reach the Hub would fail the job after the plan.

Every registered node not marked dead is a candidate, filtered by
``schedulable`` (#277). *Room* is a disk check made on the chosen node
(``GetNodeStats``), not the control machine's.

The deciding is pure over a :class:`Probes`, so the matrix is tested without a
fleet.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

logger = logging.getLogger(__name__)

MODE_CONTROL = "control"
MODE_AUTO = "auto"
NODE_PREFIX = "node:"

#: What a download target is: this machine, or one node's agent.
KIND_CONTROL = "control"
KIND_NODE = "node"

ACCEPTED = "control, auto or node:<node-id>"


@dataclass(frozen=True)
class Target:
    """Where a download runs, and why."""

    kind: str
    node_id: str = ""
    label: str = ""
    reason: str = ""

    @property
    def is_node(self) -> bool:
        return self.kind == KIND_NODE


CONTROL = Target(KIND_CONTROL, reason="the control node downloads, as it always did")


def parse_mode(value: Any) -> tuple[str, str]:
    """``(mode, node_id)`` from a ``models.download_on`` value.

    Raises ``ValueError`` naming the accepted values.
    """
    text = str(value if value is not None else MODE_CONTROL).strip()
    if text in (MODE_CONTROL, MODE_AUTO):
        return text, ""
    if text.startswith(NODE_PREFIX) and text[len(NODE_PREFIX) :].strip():
        return "node", text[len(NODE_PREFIX) :].strip()
    raise ValueError(f"models.download_on must be {ACCEPTED}; got {text!r}")


class Probes(Protocol):
    """What the decision asks of the fleet. Replaced in tests."""

    def control_has_agent(self) -> bool: ...

    def control_has_room(self, needed: int) -> bool: ...

    def node_free_bytes(self, record: Any) -> int | None: ...

    def node_reach(self, record: Any) -> str: ...


class LiveProbes:
    """The real answers: the registry, each node's own agent and its facts."""

    def control_has_agent(self) -> bool:
        from spark_pulse.config import config

        return bool(config.control_agent_enabled)

    def control_has_room(self, needed: int) -> bool:
        if needed <= 0:
            return True
        from spark_pulse import tools

        try:
            tools.models.check_disk_space(needed)
        except ValueError:
            return False
        return True

    def node_free_bytes(self, record: Any) -> int | None:
        from spark_pulse import tools

        service = tools.node_service.NodeServices()(node_ref(record))
        stats = service.get_node_stats(["disks", "hub"])
        # An agent that reports where its hub cache is says it outright; only
        # one without the ``hub_space`` capability is guessed from its mounts.
        if has_capability(record.id, CAP_HUB_SPACE):
            hub = getattr(stats, "hub", None)
            if hub is not None and getattr(hub, "path", ""):
                return int(hub.free_bytes)
        return hub_free_bytes(stats.disks)

    def node_reach(self, record: Any) -> str:
        from spark_pulse import tools

        payload = tools.outbound.reach_payload(
            tools.node_facts.facts_for(record.id),
            received_age=tools.node_facts.facts_age(record.id),
        )
        return str(payload.get("huggingface") or "unknown")


#: Agent capabilities this module depends on (#287).
CAP_HUB_SPACE = "hub_space"
CAP_TILDE_PATHS = "tilde_paths"


def has_capability(node_id: str, name: str) -> bool:
    """Whether the node's agent advertised ``name``. Unknown is no."""
    from spark_pulse import tools

    try:
        facts = tools.node_facts.facts_for(node_id)
    except Exception:  # noqa: BLE001 — never asked is unknown
        return False
    return name in list(getattr(facts, "capabilities", None) or [])


def node_ref(record: Any) -> Any:
    """The node-service handle for a registry record."""
    from spark_pulse import tools

    if getattr(record, "is_control_plane", False):
        return tools.node_service.control_node(address=record.address or "")
    return tools.node_service.node_for(
        record.address, ssh_user=getattr(record, "ssh_user", "") or ""
    )


def hub_free_bytes(disks: Any) -> int | None:
    """Free bytes of the filesystem the model cache is most likely on.

    The control plane cannot know a peer's ``$HOME`` and the agent reports
    mounts, so this takes ``/home`` when the node has a mount of its own there
    and ``/`` otherwise, falling back to the roomiest one. ``None`` when the
    node reported no disks, which is *unknown*, not full.
    """
    rows = [(str(d.mount), int(d.free_bytes)) for d in disks]
    if not rows:
        return None
    for wanted in ("/home", "/"):
        for mount, free in rows:
            if mount == wanted:
                return free
    return max(free for _, free in rows)


def _candidates() -> list[Any]:
    from spark_pulse import tools

    # A Mac runs nothing yet, so a model is never put there unasked.
    return tools.node_facts.without_macs(
        tools.node_registry.schedulable_of(tools.node_registry.list_nodes())
    )


def _all_known() -> list[Any]:
    from spark_pulse import tools

    return list(tools.node_registry.admitted_of(tools.node_registry.list_nodes()))


def _find(token: str, records: list[Any]) -> Any | None:
    """A record by id, address or name."""
    wanted = (token or "").strip()
    if not wanted:
        return None
    for record in records:
        if wanted in (record.id, record.address, record.name):
            return record
    return None


def _label(record: Any) -> str:
    return str(getattr(record, "name", "") or getattr(record, "id", ""))


def _named(token: str, probes: Probes, needed: int, *, why: str) -> Target:
    """A node the operator (or a setting) named: refused with a reason, never replaced."""
    record = _find(token, _all_known())
    if record is None:
        raise ValueError(
            f"{why}: no registered node {token!r}; name one of the nodes "
            "listed on the Nodes page"
        )
    if getattr(record, "state", "") == "dead" and not record.is_control_plane:
        raise ValueError(f"{why}: node {_label(record)} is marked dead")
    if record.is_control_plane:
        if needed and not probes.control_has_room(needed):
            raise ValueError(
                f"Not enough free disk space on the control node for "
                f"{needed / 1e9:.1f} GB"
            )
        return Target(KIND_CONTROL, reason=f"{why}: the control node")
    free = _free(record, probes)
    if needed and free is not None and free < needed:
        raise ValueError(
            f"Not enough free disk space on node {_label(record)}: "
            f"{free / 1e9:.1f} GB available, {needed / 1e9:.1f} GB required"
        )
    return Target(KIND_NODE, record.id, _label(record), f"{why}: node {_label(record)}")


def _free(record: Any, probes: Probes) -> int | None:
    try:
        return probes.node_free_bytes(record)
    except Exception as exc:  # noqa: BLE001 — a node that cannot be asked
        logger.info("free disk on %s is unknown: %s", _label(record), exc)
        return None


def resolve(
    *,
    mode: str,
    requested_node: str | None = None,
    needed_bytes: int = 0,
    deploy_node: str | None = None,
    probes: Probes | None = None,
) -> Target:
    """Decide where a download runs. Raises ``ValueError`` with the reason.

    A node named by the request wins over the setting; a node named at all is
    taken or refused, never silently swapped for another.
    """
    probes = probes or LiveProbes()
    chosen_mode, pinned = parse_mode(mode)
    if requested_node:
        return _named(requested_node, probes, needed_bytes, why="the request names it")
    if chosen_mode == "node":
        return _named(pinned, probes, needed_bytes, why="models.download_on pins it")
    if chosen_mode == MODE_CONTROL:
        return Target(KIND_CONTROL, reason="models.download_on is control")

    # auto, step 1: today's flow when the control node can do it.
    if probes.control_has_agent() and probes.control_has_room(needed_bytes):
        return Target(
            KIND_CONTROL,
            reason="the control node has an agent and room for the model",
        )
    skipped: list[str] = []
    if not probes.control_has_agent():
        skipped.append("the control node has no agent")
    else:
        skipped.append("the control node has no room for the model")

    candidates = [c for c in _candidates() if not c.is_control_plane]
    if not candidates:
        # A one-machine install has nowhere else to go: stay on the control
        # node and let its own disk check say what is wrong.
        return Target(KIND_CONTROL, reason="no other node is registered")

    # Step 2: the node the deploy will run rank 0 on.
    rank0 = _find(deploy_node or "", candidates)
    if rank0 is not None:
        reach = _safe_reach(rank0, probes)
        free = _free(rank0, probes)
        if reach != "reachable":
            skipped.append(f"{_label(rank0)} (rank 0) is {reach} to the Hub")
        elif needed_bytes and free is not None and free < needed_bytes:
            skipped.append(f"{_label(rank0)} (rank 0) has no room")
        else:
            return Target(
                KIND_NODE,
                rank0.id,
                _label(rank0),
                f"{'; '.join(skipped)}; the run's rank-0 node {_label(rank0)} downloads",
            )

    # Step 3: the roomiest node that reaches the Hub.
    best: tuple[int, Any] | None = None
    for record in candidates:
        reach = _safe_reach(record, probes)
        if reach != "reachable":
            skipped.append(f"{_label(record)} is {reach} to the Hub")
            continue
        free = _free(record, probes)
        if free is None:
            skipped.append(f"{_label(record)} did not report its disk")
            continue
        if needed_bytes and free < needed_bytes:
            skipped.append(f"{_label(record)} has no room")
            continue
        if best is None or free > best[0]:
            best = (free, record)
    if best is not None:
        record = best[1]
        return Target(
            KIND_NODE,
            record.id,
            _label(record),
            f"{'; '.join(skipped)}; {_label(record)} has the most free disk "
            "and reaches the Hub",
        )
    raise ValueError(
        "no machine can download this model: " + "; ".join(skipped)
        if skipped
        else "no machine can download this model"
    )


def names_job(token: str, job: dict[str, Any]) -> bool:
    """Whether a node a caller named is where ``job`` runs."""
    record = _find(token, _all_known())
    if record is None:
        return False
    if record.is_control_plane:
        return (job.get("target") or KIND_CONTROL) == KIND_CONTROL
    return (job.get("node") or "") == record.id


def nodes_lacking(model: str, run_nodes: list[str]) -> list[str]:
    """The run's nodes that do not hold a verified copy: the ones to fill.

    Only a multi-node run is narrowed; with fewer than two nodes there is
    nothing to decide and the list is returned as it came. A node that cannot
    be asked lacks the model: unknown is not held.
    """
    nodes = [n for n in run_nodes if n]
    if len(nodes) < 2:
        return nodes
    from spark_pulse import tools

    try:
        rows = tools.models.presence(model, list(nodes))["nodes"]
    except Exception:  # noqa: BLE001 — a presence that cannot be had is absence
        return nodes
    held = {r["node"] for r in rows if r.get("present")}
    return [n for n in nodes if n not in held]


def _safe_reach(record: Any, probes: Probes) -> str:
    try:
        return probes.node_reach(record)
    except Exception:  # noqa: BLE001 — never asked is unknown
        return "unknown"


def resolve_run(
    *,
    mode: str,
    requested_node: str | None = None,
    needed_bytes: int = 0,
    run_nodes: list[str] | None = None,
    probes: Probes | None = None,
) -> list[Target]:
    """Where a run's model is downloaded: one target, or one per node.

    A node cannot yet copy a model to another (#313), so under ``auto`` a run
    across several nodes must not take a single node's copy: the control node
    when it can do the download (it replicates outwards), else **every node of
    the run downloads for itself**, one target each. Any node that lacks room
    refuses the whole thing here, naming it, before a byte moves. A named node,
    a pinned setting and a one-node run decide as :func:`resolve` does.
    """
    probes = probes or LiveProbes()
    nodes = [n for n in (run_nodes or []) if n]
    chosen_mode, pinned = parse_mode(mode)
    pin = requested_node or (pinned if chosen_mode == "node" else "")
    if pin and nodes:
        note = pin_override_note(pin, nodes)
        if note:
            return _per_node_targets(nodes, needed_bytes, probes, why=note)
    if requested_node or chosen_mode != MODE_AUTO or len(nodes) < 2:
        return [
            resolve(
                mode=mode,
                requested_node=requested_node,
                needed_bytes=needed_bytes,
                deploy_node=nodes[0] if nodes else None,
                probes=probes,
            )
        ]
    if probes.control_has_agent() and probes.control_has_room(needed_bytes):
        return [
            Target(
                KIND_CONTROL,
                reason="the control node has an agent and room for the model",
            )
        ]
    why = (
        "the control node has no agent"
        if not probes.control_has_agent()
        else "the control node has no room for the model"
    )
    return _per_node_targets(nodes, needed_bytes, probes, why=why)


def pin_override_note(pin: str, lacking: list[str]) -> str:
    """Why a pinned or named node does not take a run's download, or ``""``.

    The pin is a default, not a cage: nodes cannot copy to each other yet
    (#313), so a pin that is not the only node lacking the model leaves the
    others to download for themselves. A pin on the control node replicates
    outwards and is always kept.
    """
    known = _all_known()
    pinned = _find(pin, known)
    if pinned is None or pinned.is_control_plane:
        return ""
    ids = {r.id for r in (_find(n, known) for n in lacking) if r is not None}
    if ids == {pinned.id}:
        return ""
    names = ", ".join(sorted(n for n in lacking if n))
    return (
        f"{_label(pinned)} is pinned for downloads but does not lack the model "
        f"alone; {names} download for themselves"
        if pinned.id in ids
        else f"{_label(pinned)} is pinned for downloads but is not among the nodes "
        f"lacking the model; {names} download for themselves"
    )


def _per_node_targets(
    nodes: list[str], needed_bytes: int, probes: Probes, *, why: str
) -> list[Target]:
    """One target per node of the run, each checked for room before any starts."""
    targets: list[Target] = []
    lacking: list[str] = []
    for token in nodes:
        record = _find(token, _all_known())
        if record is None:
            raise ValueError(f"the run names {token!r}, which is not a registered node")
        if getattr(record, "state", "") == "dead" and not record.is_control_plane:
            raise ValueError(f"node {_label(record)} of the run is marked dead")
        if record.is_control_plane:
            if needed_bytes and not probes.control_has_room(needed_bytes):
                lacking.append(_label(record))
            else:
                targets.append(Target(KIND_CONTROL, reason=f"{why}; it is on the run"))
            continue
        free = _free(record, probes)
        if needed_bytes and free is not None and free < needed_bytes:
            lacking.append(f"{_label(record)} ({free / 1e9:.1f} GB free)")
            continue
        targets.append(
            Target(
                KIND_NODE,
                record.id,
                _label(record),
                f"{why}, and nodes cannot copy to each other yet: "
                f"{_label(record)} downloads for itself",
            )
        )
    if lacking:
        raise ValueError(
            f"Not enough free disk space for {needed_bytes / 1e9:.1f} GB on "
            f"{', '.join(lacking)}; every node of a multi-node run downloads "
            "its own copy"
        )
    unique: dict[tuple[str, str], Target] = {}
    for target in targets:
        unique.setdefault((target.kind, target.node_id), target)
    return list(unique.values())
