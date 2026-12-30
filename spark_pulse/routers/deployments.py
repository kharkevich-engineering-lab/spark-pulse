"""Deployments API — plan (dry run), CRUD, launch/stop.

Every call goes through ``tools.deploy_dispatch``. Creating is always the
native runtime; acting on an existing deployment follows the record, so one
made by the removed upstream runner can still be read, stopped and deleted.

A create runs the pre-flight first and refuses a *blocked* verdict, because
every condition the pre-flight blocks on — no docker, no GPU, a port already
taken — is one the deploy would hit anyway, minutes later, with a container
already pulled and a worse error. ``skip_preflight`` bypasses it for an
operator who has judged the report wrong.
"""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from spark_pulse import tools
from spark_pulse.tools.metric_history import RETENTION_SECONDS
from spark_pulse.tools.native_runtime import MissingModelError, NativeRuntimeError
from spark_pulse.tools.runtime_errors import MemoryFitError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/deployments", tags=["deployments"])


def _preflight_gate(req: dict, params: dict[str, Any]) -> dict[str, Any] | None:
    """Run the pre-flight for a create, and refuse a blocked verdict.

    Returns the report so it can be attached to the response; raises 409 when
    the verdict blocks. A pre-flight that itself fails is logged and ignored:
    a broken checker must not become a new way for a deploy to fail.
    """
    try:
        report = tools.preflight.run(
            recipe_id=req.get("recipe_id", ""),
            engine=req.get("engine"),
            variant=req.get("variant"),
            model=req.get("model"),
            params=params,
            extra_args=req.get("extra_args") or [],
            nodes=req.get("nodes") or None,
            allow_missing_model=bool(req.get("allow_missing_model", False)),
            skip_memory_fit=bool(req.get("skip_memory_fit", False)),
        )
    except (NativeRuntimeError, ValueError):
        # The plan is bad; let the create raise the real error rather than a
        # second, vaguer one from the checker.
        return None
    except Exception:  # pragma: no cover - defensive
        logger.exception("pre-flight failed; proceeding with the deploy")
        return None

    if not report.get("can_proceed", True):
        raise HTTPException(
            status_code=409,
            detail={
                "message": report.get("summary")
                or "pre-flight found conditions that would stop this deployment",
                "preflight": report,
            },
        )
    return report


class PlanRequest(BaseModel):
    """Dry-run request — same knobs as a create, nothing is started."""

    recipe_id: str
    name: str = ""
    engine: str | None = None
    variant: str | None = None
    model: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    extra_args: list[str] = Field(default_factory=list)
    nodes: list[str] = Field(default_factory=list)
    allow_missing_model: bool = True
    skip_memory_fit: bool = False
    #: The nodes are only what the form showed under Automatic.
    automatic: bool = False
    #: The form's explicit ask for this many nodes, because its shape needs them.
    spread: int = 1


@router.get("")
def list_deployments():
    """Every run, reconciled against what the nodes are running."""
    return tools.deploy_dispatch.list_deployments()


def _memory_refusal(exc: MemoryFitError) -> HTTPException:
    """A run no node has room for: the figures as a value, beside the message."""
    return HTTPException(
        status_code=400,
        detail={"message": str(exc), "memory_fit": {"reason": exc.reason}},
    )


@router.post("/plan")
def plan_deployment(req: PlanRequest):
    """Resolve a deployment without starting it: the UI's Deploy preview.

    Returns the rendered command, image ref, model, mods and the full container
    profile so the operator can see exactly what would run.
    """
    try:
        return tools.deploy_dispatch.plan_deployment(
            recipe_id=req.recipe_id,
            engine=req.engine,
            variant=req.variant,
            model=req.model,
            params=req.params,
            extra_args=req.extra_args,
            nodes=req.nodes or None,
            allow_missing_model=req.allow_missing_model,
            skip_memory_fit=req.skip_memory_fit,
            cached=True,
        )
    except MemoryFitError as exc:
        raise _memory_refusal(exc) from exc
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/placement")
def placement_for(req: PlanRequest):
    """Where a run that names no node would go, and why: the picker's line.

    The same answer the plan, the pre-flight and the create take, asked
    without the rest of the plan. ``{"automatic": false}`` when only one node
    could take the run. A refusal (it fits nowhere) is a 400 with each node's
    figure.
    """
    try:
        placement = tools.deploy_dispatch.resolve_placement(
            req.recipe_id,
            engine=req.engine,
            variant=req.variant,
            model=req.model,
            params=req.params,
            extra_args=req.extra_args,
            nodes=req.nodes or None,
            skip_memory_fit=req.skip_memory_fit,
            automatic=req.automatic,
            spread=req.spread,
            cached=True,
        )
    except MemoryFitError as exc:
        raise _memory_refusal(exc) from exc
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return placement or {"automatic": False}


class KubernetesPlanRequest(PlanRequest):
    """The preview's body, and how the HF cache reaches a pod."""

    hf_cache: str | None = None


@router.post("/plan/kubernetes")
def plan_kubernetes(req: KubernetesPlanRequest):
    """The same run rendered as Kubernetes manifests (#164). Never applied.

    A dry run of the second backend: the manifests, their YAML, and the
    findings — what the manifests needed that the run's intent does not say.
    """
    from spark_pulse.tools.backends.kubernetes import KubernetesBackend

    try:
        return (
            KubernetesBackend()
            .plan(
                req.recipe_id,
                engine=req.engine,
                variant=req.variant,
                model=req.model,
                params=req.params,
                extra_args=req.extra_args,
                nodes=req.nodes or None,
                solo=not req.nodes,
                allow_missing_model=req.allow_missing_model,
                skip_memory_fit=req.skip_memory_fit,
                hf_cache=req.hf_cache,
            )
            .to_dict()
        )
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("")
def create_deployment(req: dict):
    """Start a run: pre-flight first, then the run is recorded and the nodes converge on it.

    A request that names no node is placed on the node the placement rule
    picks (the one with room), and the answer says which and why. With
    ``automatic: true`` the nodes are only what a form showed: the choice is
    made again here, and the run goes where the rule says now. The node is
    chosen once, here, and the pre-flight and the create both take it.
    """
    try:
        placement = _resolve(req)
    except MemoryFitError as exc:
        raise HTTPException(
            status_code=400,
            detail={"message": str(exc), "memory_fit": {"reason": exc.reason}},
        ) from exc
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    with tools.deploy_dispatch.claimed(placement) as placement:
        return _create(req, placement)


def _resolve(req: dict) -> dict[str, Any] | None:
    if tools.recipes.get_recipe(req.get("recipe_id", "")) is None:
        return None
    return tools.deploy_dispatch.resolve_placement(
        req.get("recipe_id", ""),
        engine=req.get("engine"),
        variant=req.get("variant"),
        model=req.get("model"),
        params=req.get("params") or {},
        extra_args=req.get("extra_args") or [],
        nodes=req.get("nodes") or None,
        skip_memory_fit=bool(req.get("skip_memory_fit", False)),
        automatic=bool(req.get("automatic", False)),
    )


def _create(req: dict, placement: dict[str, Any] | None):
    recipe_id = req.get("recipe_id", "")
    name = req.get("name", recipe_id)

    # Fail fast on an unknown recipe: the runtime would refuse it too, but
    # from further in and with a worse error.
    if tools.recipes.get_recipe(recipe_id) is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{recipe_id}' not found")

    # The runtime is given the caller's own params, never the recipe's
    # defaults merged in: merging makes an explicit request indistinguishable
    # from a default, and the runtime has to tell them apart to decide what to
    # refuse and how to explain it. The pre-flight gets them for the same
    # reason — otherwise it would check a port the deploy is not going to use.
    raw_params = req.get("params") or {}

    if placement is not None:
        req = {**req, "nodes": placement["nodes"]}

    preflight = None
    if not req.get("skip_preflight"):
        preflight = _preflight_gate(req, raw_params)

    try:
        created = tools.deploy_dispatch.create_deployment(
            recipe_id=recipe_id,
            name=name,
            params=raw_params,
            nodes=req.get("nodes"),
            engine=req.get("engine"),
            variant=req.get("variant"),
            model=req.get("model"),
            extra_args=req.get("extra_args") or [],
            allow_missing_model=bool(req.get("allow_missing_model", False)),
            skip_memory_fit=bool(req.get("skip_memory_fit", False)),
            placement=placement,
        )
    except MissingModelError as exc:
        # Structured, because there is something to *do* about this one and
        # the client needs the model id as a value to do it: offer the
        # download and queue this same request behind it. The prose stays for
        # any caller that only reads ``message``.
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "missing_model": {
                    "model": exc.model,
                    "recipe_id": recipe_id,
                    "name": name,
                },
            },
        ) from exc
    except MemoryFitError as exc:
        # Structured for the same reason: the dialog offers "Deploy anyway"
        # and shows the figures in its own words.
        raise HTTPException(
            status_code=400,
            detail={"message": str(exc), "memory_fit": {"reason": exc.reason}},
        ) from exc
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # The advisories are worth showing even on a create that went ahead: "the
    # image is not on rank 1 yet" explains the first four minutes of silence.
    if isinstance(created, dict) and preflight is not None:
        created["preflight"] = {
            "verdict": preflight.get("verdict"),
            "summary": preflight.get("summary"),
            "delays": preflight.get("delays"),
            "estimated_transfer_bytes": preflight.get("estimated_transfer_bytes"),
            "delaying": preflight.get("delaying"),
            "advisories": preflight.get("advisories"),
        }
    return created


@router.delete("/{deployment_id}")
def stop_or_delete_deployment(deployment_id: str, remove: bool = False):
    """Stop a run, or with ``?remove=true`` remove its record. Never one for the other.

    This used to tear every rank down on the request's own thread: head first,
    one node at a time, and on a node that had stopped answering, for as long
    as the transport waits. The decision was already made by then — what the
    browser was holding a spinner over was somebody else's timeout.

    Now the intent is recorded and returned. The reconciler is nudged rather
    than waited on, so a single healthy node still completes in well under a
    second, and a node that cannot be reached delays nothing but itself. The
    record keeps its ports until a rank is confirmed gone, which is the rule
    that stops a half-deleted deployment being redeployed on top of a container
    still holding its GPU.

    The two intents are asked for by name. A *stop* ends a live run's
    containers and keeps the record, because a finished run is history
    somebody reads; asked of a run that has already ended it changes nothing,
    so a retry of a stop that landed cannot delete the history it was meant to
    leave. A *removal* (``remove=true``) clears the record itself, on a run in
    any state, its containers going with it.
    """
    deps = tools.deploy_dispatch.list_deployments()
    dep = next((d for d in deps if d.get("id") == deployment_id), None)
    if dep is None:
        raise HTTPException(
            status_code=404, detail=f"Deployment '{deployment_id}' not found"
        )

    if remove:
        state, intent, reason = (
            tools.reconciler.SYNC_DELETING,
            None,
            "removal requested",
        )
    elif tools.run_state.is_finished(dep) or dep.get("sync") == (
        tools.reconciler.SYNC_DELETING
    ):
        # Nothing to stop: it has ended, or its removal is already under way.
        # The stop asked for is not turned into the other thing.
        return {
            "accepted": True,
            "id": deployment_id,
            "sync": dep.get("sync"),
            "intent": "stop",
            "noop": True,
            "status": dep.get("status"),
        }
    else:
        state, intent, reason = (
            tools.reconciler.SYNC_IN_PROGRESS,
            tools.reconciler.INTENT_STOP,
            "stop requested",
        )

    marked = tools.reconciler.mark(deployment_id, state, reason, intent)
    tools.reconciler.nudge()
    return {
        "accepted": True,
        "id": deployment_id,
        "sync": state,
        "intent": intent or "delete",
        "noop": False,
        "status": (marked or dep).get("status"),
    }


@router.get("/{deployment_id}")
def get_deployment(deployment_id: str):
    """One run, with its live phase."""
    dep = tools.deploy_dispatch.get_deployment(deployment_id)
    if dep is None:
        raise HTTPException(
            status_code=404, detail=f"Deployment '{deployment_id}' not found"
        )
    return dep


@router.get("/{deployment_id}/logs")
def get_logs(deployment_id: str, lines: int = 200):
    """The tail of a run's log, `lines` long."""
    logs = tools.deploy_dispatch.get_logs(deployment_id, lines)
    return {"logs": logs}


@router.get("/{deployment_id}/events")
def get_deployment_events(
    deployment_id: str, limit: int = 200, before: str | None = None
) -> dict[str, Any]:
    """This run's own timeline, newest first.

    The expanded row on Runs seeds itself from here and then appends the live
    SSE frames, which is what lets a run that finished before the page was
    opened show what happened to it. The frames are the same shape the stream
    carries — ``event_id`` included, so the page can tell a frame it already
    has from a new one.

    No 404: this answers about the event log, not about the record. A run
    whose record has been cleared has no events either, and "nothing happened
    that we still hold" is the true answer rather than an error.
    """
    return tools.event_log.history(deployment_id, limit=limit, before=before)


@router.get("/{deployment_id}/metrics")
def get_engine_metrics(
    deployment_id: str,
    window: int = Query(
        3600,
        ge=10,
        le=RETENTION_SECONDS,
        description="Seconds of history, at most 30 days",
    ),
) -> dict[str, Any]:
    """The engine's own metrics for this deployment over ``window``.

    Read from the engine's Prometheus endpoint by a background sampler. Up to an
    hour is the readings themselves, one every five seconds; a longer window, or
    one that reaches back past a restart, is points of ``step_seconds``: each a
    mean, with the ``low`` and the ``peak`` beside it. ``available`` is false whenever there is nothing honest to
    draw — the deployment is not running, the engine publishes no endpoint, it
    was started with metrics turned off, it did not answer, or it answered with
    nothing this build recognises — and ``detail`` says which, so the UI can
    explain rather than render an empty chart.
    """
    dep = tools.deploy_dispatch.get_deployment(deployment_id)
    if dep is None:
        raise HTTPException(
            status_code=404, detail=f"Deployment '{deployment_id}' not found"
        )
    return tools.engine_metrics.snapshot(deployment_id, float(window))
