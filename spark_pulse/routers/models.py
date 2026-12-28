"""Model catalogue API — catalogue, downloads, distribution and sources."""

from fastapi import APIRouter, HTTPException, Query

from spark_pulse import tools

router = APIRouter(prefix="/api/models", tags=["models"])


# ── Sources (registered before /{id:path} so they are not swallowed) ─────────


@router.get("/sources")
def get_sources():
    """The configured model sources."""
    return {"sources": tools.models.list_sources()}


@router.put("/sources")
def put_sources(req: dict):
    """Replace the configured model sources."""
    sources = req.get("sources")
    if not isinstance(sources, list):
        raise HTTPException(status_code=400, detail="sources must be a list")
    # The Hub endpoint is one of the things a node's reachability check asks,
    # so a changed mirror reaches the agents now, off this request.
    before = tools.outbound.current_probe()
    try:
        saved = tools.models.save_sources(sources)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    tools.outbound.apply_in_background(before, tools.outbound.current_probe())
    return {"sources": saved}


# ── Download jobs ────────────────────────────────────────────────────────────


@router.post("/download")
def start_download(req: dict):
    """Start a snapshot download, or answer about the one already running.

    One model is one cache entry, one blob store and one set of locks, so one
    download of it at a time. What happens when a second request arrives
    depends on whether it asks for the same thing:

    * **The same** ``source``, ``revision`` and ``allow_patterns`` — the
      running job comes back, 200. Retrying is how a deploy offers to fetch a
      model it is waiting for, and a retry must not start a second copy.
    * **Anything different** — 409, with ``detail.job`` naming the job that is
      running and has to be cancelled first. Handing back a job fetching
      other files would answer a question nobody asked: an operator who
      cancelled an unfiltered download and asked for one GGUF would be given
      back the 68 GB job they were trying to get away from.
    """
    model = str(req.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model is required")
    allow_patterns = req.get("allow_patterns")
    if allow_patterns is not None and not isinstance(allow_patterns, list):
        raise HTTPException(status_code=400, detail="allow_patterns must be a list")
    try:
        return tools.models.start_download(
            model=model,
            source=req.get("source"),
            revision=req.get("revision"),
            allow_patterns=allow_patterns,
            node=str(req.get("node") or "").strip() or None,
        )
    except tools.models.DownloadInProgress as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "job": exc.job},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/downloads")
def list_downloads():
    """Every model download job, running or finished."""
    return {"jobs": tools.models.list_downloads()}


@router.get("/downloads/{job_id}")
def get_download(job_id: str):
    """One model download job."""
    job = tools.models.get_download(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No such download job: {job_id}")
    return job


@router.post("/downloads/{job_id}/cancel")
def cancel_download(job_id: str):
    """Cancel a running model download."""
    job = tools.models.cancel_download(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"No such download job: {job_id}")
    return job


# ── Catalogue ────────────────────────────────────────────────────────────────


@router.get("")
def list_models():
    """The models in the control node's cache."""
    return {"models": tools.models.list_models()}


@router.post("/{model_id:path}/sync")
def sync_model(model_id: str, req: dict):
    """Replicate a model's cache entry to nodes, verified before publishing.

    ``deep`` hashes every file on the node as well as checking sizes, and
    ``force`` re-transfers to a node that already holds a verified copy.
    """
    nodes = req.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise HTTPException(status_code=400, detail="nodes must be a non-empty list")
    try:
        return tools.models.replicate_to_nodes(
            model_id,
            [str(n) for n in nodes],
            req.get("ssh_user"),
            revision=req.get("revision"),
            deep=bool(req.get("deep")),
            force=bool(req.get("force")),
        )
    except tools.repo_locks.RepoBusy as exc:
        # Not a bad request: the same request is fine once the copy ends.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{model_id:path}/verify")
def verify_model(
    model_id: str,
    revision: str | None = Query(None, description="Commit hash or ref name"),
    deep: bool = Query(False, description="Hash every file, not just sizes"),
    use_cli: bool = Query(
        False, description="Also cross-check against the hub with `hf cache verify`"
    ),
):
    """Verify the control node's own copy: absent, partial or verified."""
    return tools.models.verify_local(model_id, revision, deep=deep, use_cli=use_cli)


@router.get("/{model_id:path}/presence")
def model_presence(
    model_id: str,
    nodes: str = Query("", description="Comma-separated node list"),
    ssh_user: str | None = Query(None),
    revision: str | None = Query(None, description="Commit hash or ref name"),
    deep: bool = Query(False, description="Hash every file, not just sizes"),
):
    """Per node: absent, partial or verified — with what is missing if partial."""
    node_list = [n.strip() for n in nodes.split(",") if n.strip()]
    return tools.models.presence(
        model_id, node_list, ssh_user, revision=revision, deep=deep
    )


@router.get("/{model_id:path}")
def get_model(model_id: str):
    """One cached model, with its config summary and revisions."""
    model = tools.models.get_model(model_id)
    if model is None:
        raise HTTPException(status_code=404, detail=f"Model not found: {model_id}")
    return model


@router.delete("/{model_id:path}")
def delete_model(
    model_id: str,
    nodes: str = Query("", description="Comma-separated node list"),
    revision: str | None = Query(
        None, description="One revision; the whole repository when absent"
    ),
):
    """Remove a cached model, here and on whichever nodes were named.

    A model replicated to four Sparks used to be deleted from one of them,
    and the page then said it was gone. Every node answers for itself.
    """
    node_list = [n.strip() for n in nodes.split(",") if n.strip()]
    try:
        return tools.models.delete_model(model_id, node_list, revision)
    except ValueError as exc:
        message = str(exc)
        conflict = isinstance(
            exc, (tools.repo_locks.RepoBusy, tools.repo_locks.ModelInUse)
        )
        status = 409 if conflict or "in use" in message else 404
        raise HTTPException(status_code=status, detail=message) from exc
