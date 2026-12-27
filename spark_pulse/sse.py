"""SSE (Server-Sent Events) endpoints for real-time data streaming."""

import asyncio
import json
from typing import AsyncGenerator

from fastapi import APIRouter
from starlette.responses import StreamingResponse

# Use factory to get correct tools (real or mock) based on SIMULATION_MODE
from spark_pulse.tools.events import RESYNC_TYPE, EventBroadcaster
from spark_pulse import tools
from spark_pulse.tools import run_state
from starlette.concurrency import run_in_threadpool

router = APIRouter(prefix="/sse", tags=["sse"])

#: How many lines of a run's log one poll reads.
LOG_WINDOW = 1000


def _frame(data: object, event: str | None = None) -> str:
    """One SSE frame. ``default=str`` because event metadata is whatever a
    caller put there (a datetime, a path, a set); a value JSON cannot hold
    must not end the stream for every client."""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data, default=str)}\n\n"


def new_log_lines(
    previous: list[str], current: list[str]
) -> tuple[list[str], str | None]:
    """The lines of ``current`` that ``previous`` did not already show.

    Both are the last ``LOG_WINDOW`` lines of the same log, read one poll
    apart, so ``current`` is ``previous`` slid forward: some of the oldest
    lines have left the window and new ones have joined. The longest stretch
    where the end of ``previous`` is the start of ``current`` is what was
    already sent. A count cannot say that once the window is full, because the
    number of lines in it stops changing.

    Returns the new lines and, when they cannot be trusted, why:

    * ``"missed"``: the read is a full window and shares nothing with the
      last one, so more was written between two polls than a read holds and
      some lines were never seen. A short read with nothing in common is a log
      that started over (a restarted container, a cleared log): it is sent
      whole, with no claim that anything was lost.
    * ``"repeated"``: a full window that equals the last one, made of lines
      that repeat with a period (a progress dot, a heartbeat). New lines of the
      same text would slide in without changing the window at all, so "nothing
      new" cannot be told from "as many new as the window holds". The docker
      read carries no timestamps to settle it, so it is said, not guessed.
    """
    if not previous:
        return current, None
    for shift in range(len(previous)):
        size = len(previous) - shift
        if size > len(current):
            continue
        if previous[shift] == current[0] and previous[shift:] == current[:size]:
            if (
                shift == 0
                and len(previous) >= LOG_WINDOW
                and current == previous
                and _repeats(previous)
            ):
                return [], "repeated"
            return current[size:], None
    # Nothing in common. An empty read is a log that was cleared.
    if len(current) >= LOG_WINDOW:
        return current, "missed"
    return current, None


#: The longest motif that counts as a repeating log: a progress dot, a
#: heartbeat, a few lines of a loop. A window that merely starts and ends on the
#: same line is not one.
MAX_MOTIF = 50


def _repeats(lines: list[str]) -> bool:
    """Whether one short motif of lines repeats through the whole window.

    The smallest period of the window, from the prefix function: one pass over
    the lines, because this runs on the event loop at every poll. It counts only
    when the motif is at most ``MAX_MOTIF`` lines and fits at least twice.
    """
    count = len(lines)
    if count < 2:
        return False
    border = [0] * count
    for i in range(1, count):
        k = border[i - 1]
        while k and lines[i] != lines[k]:
            k = border[k - 1]
        if lines[i] == lines[k]:
            k += 1
        border[i] = k
    period = count - border[-1]
    return period <= min(MAX_MOTIF, count // 2)


async def metrics_generator() -> AsyncGenerator[str, None]:
    """Generate SSE events with memory metrics every 5 seconds."""

    def _collect() -> dict:
        # Asking every node is blocking — a gRPC round trip per node — and on
        # the loop it would stall every other stream in the process for its
        # duration. Tracking is decided inside `collect`, from each node's own
        # managed-container list, because only the node can see the process and
        # only the control plane knows what it started.
        return tools.node_stats.collect()

    while True:
        try:
            data = await run_in_threadpool(_collect)
            yield _frame(data, "metrics")
        except Exception as e:
            # Interpolating the message straight into the frame produced
            # unparseable JSON the moment it held a quote, and split the frame
            # in two the moment it held a newline — which docker and nvidia-smi
            # messages routinely do.
            yield _frame({"message": str(e)}, "error")
        await asyncio.sleep(5)


@router.get("/metrics")
async def sse_metrics():
    """Stream memory metrics via SSE."""
    return StreamingResponse(
        metrics_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


async def _native_log_generator(deployment_id: str) -> AsyncGenerator[str, None]:
    """Poll ``docker logs`` for a native deployment and emit the new lines.

    A native deployment writes to its container's stdout, not to a file, so the
    tail is a diff against what was already sent rather than a file offset.
    """
    previous: list[str] = []
    window_repeats = False
    last_status: str | None = None
    while True:
        # Both calls below reach docker, and over SSH for a remote node.
        text = await run_in_threadpool(
            tools.deploy_dispatch.get_logs, deployment_id, LOG_WINDOW
        )
        lines = [line for line in text.splitlines() if line]
        fresh, gap = new_log_lines(previous, lines)
        if gap == "repeated":
            # Say it once for as long as the window stays the same, not every
            # two seconds.
            if not window_repeats:
                window_repeats = True
                yield _frame({"reason": gap}, "gap")
        else:
            window_repeats = False
            if gap:
                # More was written between two polls than one read holds. Say
                # so rather than let the lines either side read as consecutive.
                yield _frame({"reason": gap}, "gap")
        for line in fresh:
            yield _frame({"text": line}, "log")
        if lines or not previous:
            previous = lines

        dep = await run_in_threadpool(
            tools.deploy_dispatch.get_deployment, deployment_id
        )
        if not dep:
            break
        status = dep.get("status")
        if status != last_status:
            last_status = status
            yield _frame({"status": status}, "status")
        if status in run_state.FINISHED:
            break
        await asyncio.sleep(2)


#: Sent once, last, when there will be nothing further on this stream.
#:
#: ``EventSource`` reconnects on its own whenever the server closes the
#: connection, and it has no way to be told not to. So a deployment that had
#: stopped — the generator's own exit condition — was re-streamed from the top
#: every few seconds for ever: the same lines appended again and again, which
#: an operator reads as a repeating log rather than as a reconnect. The client
#: closes the stream itself when it sees this.
END_EVENT = "event: end\ndata: {}\n\n"


async def log_generator(deployment_id: str) -> AsyncGenerator[str, None]:
    """Emit a run's log lines until it stops, or say there is no such run.

    Its record is read by id: listing the runs asks every node, and a stream
    being opened is no reason to.
    """
    dep = await run_in_threadpool(tools.deployment_records.get, deployment_id)
    if not dep:
        yield _frame({"message": "Deployment not found"}, "error")
        return
    async for chunk in _native_log_generator(deployment_id):
        yield chunk


async def _terminated_log_generator(deployment_id: str) -> AsyncGenerator[str, None]:
    """``log_generator`` with the end marker guaranteed on every exit path.

    A wrapper rather than a ``yield`` before each ``return``: the generator has
    several ways out and the one that gets forgotten is the one that leaves a
    client reconnecting for ever.

    ``else``, not ``finally``: a client that has already gone away closes this
    generator by throwing ``GeneratorExit`` into it, and yielding from a
    ``finally`` at that point is the "async generator ignored GeneratorExit"
    error. Only an orderly end gets the marker, which is the only case anyone
    is still listening for it.
    """
    async for chunk in log_generator(deployment_id):
        yield chunk
    yield END_EVENT


@router.get("/logs/{deployment_id}")
async def sse_logs(deployment_id: str):
    """Stream deployment logs via SSE."""
    return StreamingResponse(
        _terminated_log_generator(deployment_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def models_generator() -> AsyncGenerator[str, None]:
    """Stream model catalogue events (download progress, deletions) via SSE.

    Subscribes to the shared EventBroadcaster and forwards only ``model``
    events. The running loop is registered with the models tool so download
    jobs, which run on worker threads, can emit onto it.
    """
    from spark_pulse import tools

    tools.models.register_event_loop(asyncio.get_running_loop())
    broadcaster = _get_event_broadcaster()
    queue = await broadcaster.subscribe()
    try:
        while True:
            event_data = await queue.get()
            if event_data.get("type") != RESYNC_TYPE and (
                event_data.get("resource_type") != "model"
            ):
                continue
            yield _frame(event_data)
    finally:
        await broadcaster.unsubscribe(queue)


@router.get("/models")
async def sse_models():
    """Stream model download progress via SSE."""
    return StreamingResponse(
        models_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def images_generator() -> AsyncGenerator[str, None]:
    """Stream engine image events (pull progress, deletions, syncs) via SSE.

    Same shape as ``/sse/models``: subscribe to the shared broadcaster, forward
    only ``image`` events, and hand the running loop to the images tool so pull
    jobs on worker threads can emit onto it.

    Image pulls that happen *inside* a deploy are deployment-scoped and reach
    ``/sse/events/deployments`` instead — they belong to that deployment's
    timeline, not to the catalogue.
    """
    from spark_pulse import tools

    tools.images.register_event_loop(asyncio.get_running_loop())
    broadcaster = _get_event_broadcaster()
    queue = await broadcaster.subscribe()
    try:
        while True:
            event_data = await queue.get()
            if event_data.get("type") != RESYNC_TYPE and (
                event_data.get("resource_type") != "image"
            ):
                continue
            yield _frame(event_data)
    finally:
        await broadcaster.unsubscribe(queue)


@router.get("/images")
async def sse_images():
    """Stream engine image pull progress via SSE."""
    return StreamingResponse(
        images_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ── Deployment events SSE ────────────────────────────────────────────────────

# Module-level event broadcaster singleton
_event_broadcaster: EventBroadcaster | None = None


def _get_event_broadcaster() -> EventBroadcaster:
    """Get or create the default event broadcaster."""
    global _event_broadcaster
    if _event_broadcaster is None:
        _event_broadcaster = EventBroadcaster()
    return _event_broadcaster


async def deployment_events_generator() -> AsyncGenerator[str, None]:
    """Stream deployment events via SSE.

    Subscribes to the EventBroadcaster and yields events as they arrive.
    """
    # Native deploys run on request and worker threads; hand them this loop so
    # their lifecycle events reach the broadcaster.
    tools.native_runtime.register_event_loop(asyncio.get_running_loop())
    broadcaster = _get_event_broadcaster()
    queue = await broadcaster.subscribe()
    try:
        while True:
            event_data = await queue.get()
            yield _frame(event_data)
    finally:
        await broadcaster.unsubscribe(queue)


@router.get("/events/deployments")
async def sse_deployment_events():
    """Stream deployment lifecycle events via SSE.

    Events include the plan, the image pull, each container starting, mods
    applied, readiness and completion or failure.
    """
    return StreamingResponse(
        deployment_events_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
