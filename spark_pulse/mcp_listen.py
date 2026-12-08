"""``subscriptions/listen``: one long-lived stream of change notifications.

What this server can say changed:

* **a resource** (``resourceSubscriptions``) — each one watched is re-read every
  ``POLL_SECONDS`` through the same tool that serves it, and its contents
  compared with the last reading. Polling rather than hooking each store is a
  choice: every resource is answered by a tool, so this needs nothing from
  any of them, and a change is a change whichever path made it.
* **a task** (``taskIds``, the Tasks extension) — pushed as it happens.

What it cannot: the tool, prompt and resource *lists* are fixed for the life
of the process, so ``toolsListChanged``, ``promptsListChanged`` and
``resourcesListChanged`` are left out of the acknowledgement, as the spec
asks of a filter the server does not support.

The stream ends when the client closes it, or — gracefully, with a result —
once there is nothing left to watch: no resources, and every task finished
and reported.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, Awaitable, Callable

from spark_pulse import mcp_resources, mcp_tasks

META_SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
POLL_SECONDS = 5.0

ReadResource = Callable[[str], Awaitable[Any]]
Emit = Callable[[dict[str, Any]], Awaitable[None]]


class ListenError(ValueError):
    """A filter that cannot be honoured; carries the JSON-RPC error."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


async def accepted_filter(
    params: dict[str, Any], *, subject: str, has_tasks: bool
) -> dict[str, Any]:
    """The part of the requested filter this server will honour.

    Raises :class:`ListenError` for a malformed filter, or for task ids from a
    client that did not declare the Tasks extension (the extension requires
    ``-32021`` for that).
    """
    wanted = params.get("notifications")
    if not isinstance(wanted, dict):
        raise ListenError(-32602, "subscriptions/listen needs a notifications filter")
    accepted: dict[str, Any] = {}
    uris = wanted.get("resourceSubscriptions")
    if uris is not None:
        if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
            raise ListenError(-32602, "resourceSubscriptions must be a list of URIs")
        known = [u for u in dict.fromkeys(uris) if mcp_resources.resolve(u)]
        if known:
            accepted["resourceSubscriptions"] = known
    task_ids = wanted.get("taskIds")
    if task_ids is not None:
        if not has_tasks:
            raise ListenError(
                -32021,
                "Missing required client capability",
                {"requiredCapabilities": {"extensions": {mcp_tasks.EXTENSION: {}}}},
            )
        if not isinstance(task_ids, list):
            raise ListenError(-32602, "taskIds must be a list")
        mine = [
            t
            for t in dict.fromkeys(task_ids)
            if await mcp_tasks.get(t, subject) is not None
        ]
        if mine:
            accepted["taskIds"] = mine
    return accepted


def _fingerprint(contents: Any) -> str:
    return hashlib.sha256(
        json.dumps(contents, sort_keys=True, default=str).encode()
    ).hexdigest()


async def run(
    subscription_id: Any,
    accepted: dict[str, Any],
    *,
    subject: str,
    emit: Emit,
    read_resource: ReadResource,
) -> dict[str, Any]:
    """Serve the stream until the client closes it or nothing is left.

    Returns the graceful-close result (its ``_meta`` names the subscription).
    """
    meta = {META_SUBSCRIPTION: subscription_id}
    await emit(
        {
            "jsonrpc": "2.0",
            "method": "notifications/subscriptions/acknowledged",
            "params": {"_meta": dict(meta), "notifications": accepted},
        }
    )
    uris: list[str] = accepted.get("resourceSubscriptions", [])
    task_ids: list[str] = accepted.get("taskIds", [])

    queues = {task_id: mcp_tasks.watch(task_id) for task_id in task_ids}
    open_tasks: set[str] = set()
    try:
        # A task that ended before the stream opened is reported once, now.
        for task_id in task_ids:
            record = await mcp_tasks.get(task_id, subject)
            if record is not None and record.status in mcp_tasks.TERMINAL:
                await _task_note(emit, meta, record.wire())
            else:
                open_tasks.add(task_id)

        seen: dict[str, str] = {}
        for uri in uris:
            seen[uri] = _fingerprint(await read_resource(uri))

        loop = asyncio.get_running_loop()
        next_poll = loop.time() + POLL_SECONDS
        while uris or open_tasks:
            timeout = max(0.0, next_poll - loop.time()) if uris else None
            getters = {asyncio.ensure_future(queues[t].get()): t for t in open_tasks}
            if getters:
                done, pending = await asyncio.wait(
                    getters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                for future in pending:
                    future.cancel()
                for future in done:
                    wire = future.result()
                    await _task_note(emit, meta, wire)
                    if wire.get("status") in mcp_tasks.TERMINAL:
                        open_tasks.discard(getters[future])
            elif timeout:
                await asyncio.sleep(timeout)
            if uris and loop.time() >= next_poll:
                next_poll = loop.time() + POLL_SECONDS
                for uri in uris:
                    fingerprint = _fingerprint(await read_resource(uri))
                    if fingerprint != seen.get(uri):
                        seen[uri] = fingerprint
                        await emit(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/resources/updated",
                                "params": {"_meta": dict(meta), "uri": uri},
                            }
                        )
    finally:
        for task_id, queue in queues.items():
            mcp_tasks.unwatch(task_id, queue)
    return {"_meta": dict(meta)}


async def _task_note(emit: Emit, meta: dict[str, Any], wire: dict[str, Any]) -> None:
    await emit(
        {
            "jsonrpc": "2.0",
            "method": "notifications/tasks",
            "params": {"_meta": dict(meta), **wire},
        }
    )


__all__ = ["ListenError", "POLL_SECONDS", "accepted_filter", "run"]
