"""Deployments queued behind a model download.

The path an operator takes: they deploy a recipe, the model is not here, and
instead of a 400 telling them to go and download it they are offered the
download. Accepting posts the same body here, which starts the fetch and
records the deployment to run when it lands.

Its own prefix rather than a sub-path of ``/api/deployments``, because that
router ends in ``GET /{deployment_id}`` — a catch-all that would swallow
``/scheduled`` and answer 404 for a deployment by that name.
"""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from spark_pulse import tools
from spark_pulse.tools import intent as run_intent
from spark_pulse.tools.native_runtime import NativeRuntimeError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/scheduled-deploys", tags=["deployments"])


def _with_run(entry: dict[str, Any]) -> dict[str, Any]:
    """The entry, plus what the run it started is doing now.

    ``done`` means the deployment was *created*. Creating one returns before
    the image is pulled and the engine is up, so a run that then failed —
    an image with no build for the node's platform, an engine that died —
    left the Models page saying "Deployed" over a run in ``error``. The
    record is read as stored (``deployment_records``, no probe of the nodes),
    because this list is polled and the Runs page is where a run is watched.
    ``run`` is ``None`` before a deployment exists and when its record has
    since been removed.
    """
    run = None
    deployment_id = str(entry.get("deployment_id") or "")
    if deployment_id:
        record = tools.deployment_records.get(deployment_id)
        if record is not None:
            run = {
                "id": deployment_id,
                "status": str(record.get("status") or ""),
                "error": str(record.get("error_message") or ""),
            }
    return {**entry, "run": run}


@router.get("")
def list_scheduled(active_only: bool = False) -> list[dict[str, Any]]:
    """Every scheduled run, or only the active ones."""
    return [
        _with_run(entry)
        for entry in tools.scheduled_deploys.listing(active_only=active_only)
    ]


@router.get("/{entry_id}")
def get_scheduled(entry_id: str) -> dict[str, Any]:
    """One entry by id, so a caller holding one can follow it without the list.

    Declared before the POST purely for reading order; the two never collide,
    since a path parameter on GET cannot swallow the collection's own POST.
    """
    entry = tools.scheduled_deploys.get(entry_id)
    if entry is None:
        raise HTTPException(
            status_code=404, detail=f"Scheduled deploy '{entry_id}' not found"
        )
    return _with_run(entry)


def _start_downloads(repo: str, **kwargs: Any) -> list[dict[str, Any]]:
    """Start the jobs that fetch ``repo``, a refusal worded as an HTTP answer."""
    try:
        return tools.models.start_downloads(repo, **kwargs)
    except tools.models.DownloadInProgress as exc:
        raise HTTPException(
            status_code=409, detail={"message": str(exc), "job": exc.job}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — disk, network, hub all land here
        logger.exception("could not start the download of %s", repo)
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _start_all(
    req: dict,
    plan: dict[str, Any],
    model: str,
    model_present: bool,
    missing: list[dict[str, Any]],
    run_nodes: list[str],
    jobs: list[dict[str, Any]],
) -> None:
    """Start the model's jobs and each missing extra's, into ``jobs`` as they
    start, so a refusal half way leaves the caller the ones to call off."""
    if not model_present:
        # Only the files this run reads: a GGUF repository holds every
        # packing, and the recipe names one. Empty patterns are the whole
        # repository.
        jobs += _start_downloads(
            model,
            source=req.get("source"),
            revision=req.get("revision"),
            allow_patterns=list(plan.get("model_patterns") or []) or None,
            run_nodes=run_nodes,
        )
    for extra in missing:
        # No revision: the request's is the model's.
        jobs += _start_downloads(
            str(extra["repo"]),
            source=req.get("source"),
            allow_patterns=list(extra.get("patterns") or []) or None,
            run_nodes=run_nodes,
        )


@router.post("")
def schedule_deploy(req: dict) -> dict[str, Any]:
    """Start the downloads a run is missing, and deploy this request after them.

    The model, and any repository the recipe's ``downloads`` names that is not
    here; the deployment waits for every one of the jobs.

    The body is a create body — the same one that just came back with a
    missing model — so the client re-sends what it already had rather than
    assembling a second, subtly different request.
    """
    from spark_pulse.tools import leadership

    # Before anything starts: a standby must not begin a download it cannot
    # then record a deploy behind.
    if not leadership.is_leader():
        raise leadership.NotLeader("only the leader queues a scheduled deploy")
    recipe_id = req.get("recipe_id", "")
    if tools.recipes.get_recipe(recipe_id) is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{recipe_id}' not found")

    # A refusal by memory is seen here, when the schedule is made, and not at
    # fire time after a long download; ``skip_memory_fit`` is carried on the
    # entry when the caller chose to go past it.
    skip_memory_fit = bool(req.get("skip_memory_fit", False))

    # Which model, asked of the planner rather than of the request: the recipe
    # supplies it when the caller does not, and only the planner knows the
    # resolution rules. ``allow_missing_model`` is what makes it answer at all
    # for the case we are here about.
    try:
        plan = tools.deploy_dispatch.plan_deployment(
            recipe_id=recipe_id,
            engine=req.get("engine"),
            variant=req.get("variant"),
            model=req.get("model"),
            params=req.get("params") or {},
            extra_args=req.get("extra_args") or [],
            nodes=req.get("nodes") or None,
            allow_missing_model=True,
            skip_memory_fit=skip_memory_fit,
            automatic=bool(req.get("automatic", False)),
        )
    except NativeRuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    model = str(plan.get("model") or "")
    if not model:
        raise HTTPException(
            status_code=400,
            detail="this recipe does not name a model, so there is nothing to "
            "download; deploy it directly",
        )
    model_present = bool(plan.get("model_present", True))
    # The other repositories the recipe's ``downloads`` names, as the plan
    # resolved them; the ones not here are fetched beside the model.
    missing = [
        extra
        for extra in plan.get("downloads") or []
        if isinstance(extra, dict)
        and extra.get("repo")
        and not extra.get("present", True)
    ]
    if model_present and not missing:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"model '{model}' is already here; deploy it directly",
                "model": model,
            },
        )

    # Where the run lands: its own nodes, or for a solo run the control node,
    # so a `download_on: node:<peer>` pin cannot put the model on a machine
    # the run will not use (#392).
    run_nodes = run_intent.landing_nodes(list(plan.get("nodes") or []))
    jobs: list[dict[str, Any]] = []
    # A job this request starts is ours to call off if a later one refuses; a
    # job that was already running (a retry gets it back) belongs to somebody else.
    already = {str(j.get("id") or "") for j in tools.models.list_downloads()}
    try:
        _start_all(req, plan, model, model_present, missing, run_nodes, jobs)
    except HTTPException:
        for started in jobs:
            job_id = str(started.get("id") or "")
            if job_id and job_id not in already:
                tools.models.cancel_download(job_id)
        raise

    job = jobs[0]
    entry = tools.scheduled_deploys.schedule(
        model=model,
        download_job_id=str(job.get("id") or ""),
        download_job_ids=[str(j.get("id") or "") for j in jobs],
        extra_repos=[str(extra["repo"]) for extra in missing],
        job_targets={
            str(j["id"]): {"model": str(j.get("model") or ""), "node": str(j["node"])}
            for j in jobs
            if j.get("id") and j.get("node")
        },
        request={
            "recipe_id": recipe_id,
            "name": req.get("name") or recipe_id,
            "params": req.get("params") or {},
            # Resolved now, before the download starts, so the model goes to
            # the node the run will use and nothing moves it in between.
            "nodes": (plan.get("placement") or {}).get("nodes") or req.get("nodes"),
            "placement": plan.get("placement"),
            "engine": req.get("engine"),
            "variant": req.get("variant"),
            "model": model,
            "extra_args": req.get("extra_args") or [],
            "skip_memory_fit": skip_memory_fit,
        },
    )
    # The download is part of the answer: the client that just asked for this
    # needs the job id to follow progress without a second round trip.
    entry["download"] = job
    entry["downloads"] = jobs
    return entry


@router.delete("/{entry_id}")
def cancel_scheduled(entry_id: str, cancel_download: bool = True) -> dict[str, Any]:
    """Call it off. By default the download goes too — see ``tools``.

    409 once the run is being created: that cannot be called off.
    """
    try:
        entry = tools.scheduled_deploys.cancel(
            entry_id, cancel_download=cancel_download
        )
    except tools.scheduled_deploys.AlreadyDeploying as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if entry is None:
        raise HTTPException(
            status_code=404, detail=f"Scheduled deploy '{entry_id}' not found"
        )
    return entry
