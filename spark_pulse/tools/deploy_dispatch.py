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

from typing import Any

from spark_pulse import tools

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
) -> dict[str, Any]:
    """Start a deployment on the backend that owns the request.

    ``params`` is what the caller actually asked for, not the recipe's defaults
    merged in: the native path needs to tell an explicit setting apart from a
    default when it decides what to refuse and how to explain it.
    """
    started = tools.backends.backend_for(params).start(
        recipe_id,
        name,
        params,
        nodes=nodes,
        engine=engine,
        variant=variant,
        model=model,
        extra_args=extra_args,
        allow_missing_model=allow_missing_model,
        skip_memory_fit=skip_memory_fit,
    )
    if isinstance(started, dict):
        started = {k: v for k, v in started.items() if k != "resume"}
    return started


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
    """Dry run: resolve everything a create would, start nothing."""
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
