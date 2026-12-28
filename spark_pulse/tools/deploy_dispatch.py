"""The deployment API's one entry point, over a run backend.

This module is what the routers, the MCP tools, the reconciler and startup
recovery call. It asks :func:`tools.backends.backend_for` which backend owns a
run — Docker on every node through that node's agent, the only one today —
and calls the :class:`~spark_pulse.tools.backends.RunBackend` protocol on it.
All it adds is adaptation: a plan comes back as a dict, a status read is a
live one rather than the stored row. Nothing here branches on a record's
``runtime`` field — that field is a note about how a run was made, not a
choice about where to send it.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.tools import node_choice, recipe_fit, runtime_errors
from spark_pulse.tools.runtime_errors import NativeRuntimeError

#: The backend every run was started on before records said which.
LEGACY_BACKEND = "docker"


def _with_serves(record: dict[str, Any]) -> dict[str, Any]:
    """The record as served, with ``serves``, ``backend``, ``sync`` and ``phase`` always said.

    A record written before ``serves`` existed — or adopted from a container
    nobody recorded — was started as chat, since nothing else could be; one
    written before ``backend`` existed ran on Docker, since nothing else
    could, and has no intent to hash, so ``intent_hash`` reads ``None`` rather
    than a hash it never had. Filled in on the way out rather than written
    back: the row stays what was stored.
    """
    filled = dict(record)
    # What a resumed wait reads back (the artifact, the narrowing patterns, the
    # run's own timeout) is the backend's, not part of what a run says of itself.
    filled.pop("resume", None)
    if not filled.get("serves"):
        filled["serves"] = tools.recipe_schema.serves_of(record)
    if not filled.get("backend"):
        filled["backend"] = LEGACY_BACKEND
    filled.setdefault("intent", None)
    filled.setdefault("intent_hash", None)
    # A healthy run was written without a `sync`, so it read null: "nothing in
    # flight" is a value, and a page should not have to know that absent means
    # settled. `liveness_checked_at` is when the liveness loop last looked at
    # the run, so a loop that has stalled is visible as a stale time.
    filled["sync"] = tools.reconciler.sync_state(record)
    filled["liveness_checked_at"] = tools.reconciler.liveness_checked_at(
        str(record.get("id") or "")
    )
    # The one state a page renders (#205), derived from the fields the record
    # keeps apart. Always recomputed: a stored `phase` would be a second copy
    # of `status`/`sync` that could disagree with them.
    filled.update(tools.run_state.phase_fields(filled))
    return filled


def _backend(deployment_id: str) -> Any:
    """The backend that owns a run, chosen from its record when there is one."""
    return tools.backends.backend_for(
        tools.deployment_records.get(deployment_id) or deployment_id
    )


def list_deployments() -> list[dict[str, Any]]:
    """Every deployment, reconciled against what the nodes are running."""
    return sorted(
        (_with_serves(d) for d in tools.backends.backend_for().list_runs()),
        key=lambda d: str(d.get("created_at") or ""),
    )


#: Held from the moment an unnamed run's node is chosen until its record is
#: written, so two creates at the same moment each see the other's claim on
#: the memory instead of both choosing the node that had room.
_placing = threading.RLock()


def placing() -> threading.RLock:
    """The lock a caller holds across resolve, pre-flight and create."""
    return _placing


def _control_record() -> Any | None:
    try:
        # registry-all: the control node is found whatever its admission state
        return next(
            (n for n in tools.node_registry.list_nodes() if n.is_control_plane), None
        )
    except Exception:  # noqa: BLE001 - an unreadable registry names no control node
        return None


def normalize_nodes(nodes: list[str] | None) -> list[str] | None:
    """A lone named control node is the unnamed solo run it always was.

    It plans on 127.0.0.1 with no multi-node warning, not as a cluster of one
    on the machine's LAN address. Left alone when this machine may not run
    anything (control-only, not schedulable, a Mac): the planner refuses it
    with its reason.
    """
    named = [str(n) for n in (nodes or []) if str(n).strip()]
    if len(named) != 1:
        return named or None
    control = _control_record()
    if (
        control is None
        or not config.control_agent_enabled
        or not control.schedulable
        or tools.node_facts.is_mac(control.id)
    ):
        return named
    address = named[0]
    if address == control.address or address in control.fabric_addresses:
        return None
    try:
        if tools.node_service.is_local_address(address):
            return None
    except Exception:  # noqa: BLE001 - best effort; the address still names it
        pass
    return named


def _candidate_for(record: Any, ask: dict[str, Any]) -> node_choice.Candidate | None:
    """One node as the pre-flight sees this run on it; ``None`` when the
    recipe cannot run there at all (a platform, an engine, a constraint)."""
    is_control = bool(record.is_control_plane)
    candidate = node_choice.Candidate(
        id=record.id,
        label=record.label,
        address=record.address,
        is_control=is_control,
    )
    nodes = None if is_control else [record.address]
    try:
        plan = _plan_named(nodes=nodes, **ask)
    except runtime_errors.MemoryFitError as exc:
        candidate.fits = False
        candidate.memory_ok = False
        candidate.why_not = exc.reason
        return candidate
    except NativeRuntimeError:
        return None
    try:
        report = tools.preflight.run(plan=plan)
    except Exception as exc:  # noqa: BLE001 - a node that cannot be asked
        candidate.readable = False
        candidate.why_not = str(exc)[:200] or type(exc).__name__
        return candidate
    entry = next(iter(plan.get("memory_budget") or []), None) or {}
    left = entry.get("left_bytes")
    claim = entry.get("claim_bytes")
    candidate.free_bytes = entry.get("free_bytes")
    candidate.holders = [
        str(h.get("name") or h.get("id")) for h in entry.get("holders") or []
    ]
    if left is not None:
        candidate.left_bytes = int(left) - int(claim or 0)
    for check in report.get("checks") or []:
        if check.get("id") == tools.preflight.CHECK_REACHABILITY and (
            check.get("status") == tools.preflight.STATUS_FAIL
        ):
            candidate.readable = False
            candidate.why_not = str(check.get("observed") or "")
    if candidate.readable and entry and entry.get("total_bytes") is None:
        # An agent that gave no memory figure leaves the node unread, not full.
        candidate.readable = False
        candidate.why_not = str(entry.get("reason") or "it reported no memory")
    if entry.get("fits") is False:
        candidate.memory_ok = False
    if not report.get("can_proceed", True) or entry.get("fits") is False:
        candidate.fits = False
        if not candidate.why_not:
            candidate.why_not = str(report.get("summary") or "")
    candidate.broken_memory = any(
        check.get("id") == tools.preflight.CHECK_MEMORY_SHAPE
        and (check.get("detail") or {}).get("no_unbroken_block")
        for check in report.get("checks") or []
    )
    candidate.ready = report.get("verdict") == tools.preflight.VERDICT_READY
    return candidate


def _asked_for(params: dict[str, Any] | None) -> int:
    """The nodes the caller's own parallelism occupies: one GPU per node."""
    asked = 1
    for key in ("tensor_parallel", "pipeline_parallel"):
        try:
            asked *= max(1, int((params or {}).get(key) or 1))
        except (TypeError, ValueError):
            pass
    return asked


def resolve_placement(
    recipe_id: str,
    *,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    skip_memory_fit: bool = False,
) -> dict[str, Any] | None:
    """Where a run that names no node goes, by the one rule in :mod:`node_choice`.

    ``None`` when the caller named nodes, or only one node could take the run
    (a one-machine install is unchanged). Otherwise the answer: the nodes to
    send (a lone control node as the control node's own address, which the
    planner reads as the unnamed solo run), the reason in one line, any
    warning, and every candidate's figures. Raises :class:`NativeRuntimeError`
    when it fits nowhere, with each node's figure.

    A recipe that spans several nodes takes the control node and then the
    lowest ids, as before: the pre-flight judges the set at create.
    """
    if nodes:
        return None
    recipe = tools.recipes.get_recipe(recipe_id)
    if recipe is None:
        return None
    try:
        records = list(tools.node_registry.list_nodes())
        pool = [
            n
            for n in tools.node_facts.without_macs(
                tools.node_registry.schedulable_of(records)
            )
            if n.address
        ]
    except Exception:  # noqa: BLE001 - the planner reports an unreadable registry
        return None
    if len(pool) < 2:
        return None
    needed = max(recipe_fit.nodes_needed(recipe), _asked_for(params))
    warnings: list[str] = []
    if needed > 1:
        ranked = sorted(pool, key=lambda n: (not n.is_control_plane, n.id))[:needed]
        if len(ranked) < needed:
            return None
        chosen_nodes = ranked
        candidates = [
            node_choice.Candidate(
                id=n.id, label=n.label, address=n.address, is_control=n.is_control_plane
            )
            for n in pool
        ]
        reason = (
            f"{', '.join(n.label for n in chosen_nodes)}: the recipe spans "
            f"{needed} nodes"
        )
    else:
        ask = {
            "recipe_id": recipe_id,
            "engine": engine,
            "variant": variant,
            "model": model,
            "params": params or {},
            "extra_args": extra_args or [],
            "allow_missing_model": True,
            "skip_memory_fit": skip_memory_fit,
        }
        with ThreadPoolExecutor(max_workers=len(pool)) as workers:
            found = list(workers.map(lambda r: _candidate_for(r, ask), pool))
        candidates = [c for c in found if c is not None]
        if not candidates:
            # The recipe runs nowhere here: the plain planner says why.
            _plan_named(nodes=None, **ask)
            return None
        try:
            picked, warnings = node_choice.choose(candidates, 1)
        except ValueError as exc:
            # Memory, and the caller may go past it: the same refusal a
            # single node gives, with every node's figure.
            raise runtime_errors.MemoryFitError(recipe_id, str(exc)) from exc
        by_id = {n.id: n for n in pool}
        chosen_nodes = [by_id[c.id] for c in picked]
        reason = node_choice.reason_for(picked[0], node_choice.rank(candidates))
    addresses = [n.address for n in chosen_nodes]
    return {
        "automatic": True,
        "nodes": addresses,
        "labels": [n.label for n in chosen_nodes],
        "reason": reason,
        "warnings": warnings,
        "candidates": [c.to_dict() for c in node_choice.rank(candidates)],
    }


def _placement_note(placement: dict[str, Any]) -> dict[str, Any]:
    """What the run's record keeps of how its node was chosen."""
    return {
        "automatic": True,
        "nodes": placement["labels"],
        "reason": placement["reason"],
        "warnings": placement["warnings"],
    }


def create_deployment(
    recipe_id: str,
    name: str,
    params: dict[str, Any],
    nodes: list[str] | None = None,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    extra_args: list[str] | None = None,
    allow_missing_model: bool = False,
    skip_memory_fit: bool = False,
    placement: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start a deployment on the backend that owns the request.

    ``params`` is what the caller actually asked for, not the recipe's defaults
    merged in: the native path needs to tell an explicit setting apart from a
    default when it decides what to refuse and how to explain it.

    A request that names no node is placed here, once, and the node is on the
    run's record with the reason. Choosing and recording happen under one
    lock, so a second create sees the first one's claim.
    """
    with _placing:
        # A caller that already resolved (the router, which showed it to the
        # pre-flight) hands the answer in; its nodes are in ``nodes``.
        if placement is None:
            placement = resolve_placement(
                recipe_id,
                engine=engine,
                variant=variant,
                model=model,
                params=params,
                extra_args=extra_args,
                nodes=nodes,
                skip_memory_fit=skip_memory_fit,
            )
            if placement is not None:
                nodes = placement["nodes"]
        note = _placement_note(placement) if placement is not None else None
        started = tools.backends.backend_for(params).start(
            recipe_id,
            name,
            params,
            nodes=normalize_nodes(nodes),
            engine=engine,
            variant=variant,
            model=model,
            extra_args=extra_args,
            allow_missing_model=allow_missing_model,
            skip_memory_fit=skip_memory_fit,
            placement=note,
        )
        if isinstance(started, dict):
            started = {k: v for k, v in started.items() if k != "resume"}
    return started


def _plan_named(
    recipe_id: str,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    allow_missing_model: bool = True,
    skip_memory_fit: bool = False,
) -> dict[str, Any]:
    """The plan for the nodes as named (none: this machine), never placed."""
    nodes = normalize_nodes(nodes)
    return (
        tools.backends.backend_for(params)
        .plan(
            recipe_id,
            engine=engine,
            variant=variant,
            model=model,
            params=params or {},
            extra_args=extra_args or [],
            nodes=nodes,
            solo=not nodes,
            allow_missing_model=allow_missing_model,
            skip_memory_fit=skip_memory_fit,
        )
        .to_dict()
    )


def plan_deployment(
    recipe_id: str,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    allow_missing_model: bool = True,
    skip_memory_fit: bool = False,
) -> dict[str, Any]:
    """Dry run: resolve everything a create would, start nothing.

    With no node named the answer carries ``placement``: where the run would
    go and why, which the form shows and then sends back as the node.
    """
    placement = resolve_placement(
        recipe_id,
        engine=engine,
        variant=variant,
        model=model,
        params=params,
        extra_args=extra_args,
        nodes=nodes,
        skip_memory_fit=skip_memory_fit,
    )
    plan = _plan_named(
        recipe_id,
        engine=engine,
        variant=variant,
        model=model,
        params=params,
        extra_args=extra_args,
        nodes=placement["nodes"] if placement is not None else nodes,
        allow_missing_model=allow_missing_model,
        skip_memory_fit=skip_memory_fit,
    )
    if placement is not None:
        plan["placement"] = placement
    return plan


def check_liveness(deployment_id: str) -> dict[str, Any]:
    """Ask the run's backend whether its engine is still there (#354)."""
    return _backend(deployment_id).check_liveness(deployment_id)


def guard_stopped(
    deployment_id: str, message: str, killed: bool = False, container: str = ""
) -> dict[str, Any]:
    """A node's memory guard stopped one of this run's containers: settle the
    run, through its backend, as ``error`` with ``message``. ``container`` is
    the name of the container the guard stopped; a run whose current containers
    do not include it was replaced since, and is left alone."""
    return _backend(deployment_id).guard_stopped(
        deployment_id, message, killed, container
    )


def stop_deployment(deployment_id: str) -> dict[str, Any] | None:
    return _backend(deployment_id).stop(deployment_id)


def delete_deployment(deployment_id: str) -> bool:
    return _backend(deployment_id).delete(deployment_id)


def get_logs(deployment_id: str, lines: int = 200) -> str:
    return _backend(deployment_id).logs(deployment_id, lines)


def get_deployment(deployment_id: str) -> dict[str, Any] | None:
    """One deployment, with the status the nodes report rather than the row."""
    record = tools.deployment_records.get(deployment_id)
    if record is None:
        return None
    live = tools.backends.backend_for(record).status(deployment_id)
    return _with_serves(live) if live is not None else None
