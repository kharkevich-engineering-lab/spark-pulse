"""Monitoring API — what every node is doing.

``GET /api/memory`` answers for the whole cluster: ``nodes`` carries one block
per registered node, control plane first. There were three sub-endpoints
answering for this machine alone; nothing called them, and an endpoint that
silently means "the control node" is the defect this page was fixed for.

Nothing here reads hardware. Each node is asked through its own agent —
including this one — so the page does not depend on which machine the control
plane happens to be installed on.
"""

from fastapi import APIRouter, HTTPException, Path, Query

from spark_pulse import tools
from spark_pulse.tools.metric_history import RETENTION_SECONDS

router = APIRouter(prefix="/api/memory", tags=["memory"])


@router.get("")
def get_all_memory():
    """One memory and GPU block per registered node, control plane first."""
    return tools.node_stats.collect()


@router.get("/history")
def get_usage_history(
    window: int = Query(
        3600,
        ge=10,
        le=RETENTION_SECONDS,
        description="Seconds of history, at most 30 days",
    ),
    since: float | None = Query(
        None, description="Unix seconds: return only readings newer than this"
    ),
    node_id: str = Query("", description="Only this node"),
):
    """GPU use, temperature, power and memory of every node over ``window``.

    Up to an hour is the readings themselves, one every ten seconds. A longer
    window, or one that reaches back past a restart, is points of
    ``step_seconds``: each a mean, with the ``low`` and the ``peak`` beside it.
    ``since`` returns only what is newer, so a page loads the window
    once and then polls for the difference. A node that stopped answering keeps
    the readings it gave: ``available`` is false and ``reason`` says why.
    """
    if node_id and tools.node_registry.get_node(node_id) is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.usage_history.snapshot(float(window), since, node_id)


@router.delete("/processes/{pid}")
def kill_gpu_process(
    pid: int = Path(ge=2, le=2**31 - 1),
    node: str = Query("", description="Address of the node the process is on"),
    force: bool = Query(False, description="SIGKILL rather than SIGTERM"),
):
    """End one GPU process, on whichever node holds it.

    A process inside a container this control plane started is ended by
    stopping that container — killing the process inside it would leave the
    container behind holding its ports. Anything else is signalled through the
    node's agent, which is why the button now works on a node that is not this
    one.
    """
    result = tools.node_stats.terminate(pid, node, force)
    if not result.get("killed") and not result.get("unread"):
        error = str(result.get("error") or "")
        if "no such process" in error.lower():
            raise HTTPException(status_code=404, detail=f"Process {pid} not found")
        if "not permitted" in error.lower() or "permission" in error.lower():
            raise HTTPException(
                status_code=403, detail=f"Not permitted to signal process {pid}"
            )
    return result
