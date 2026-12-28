"""Tidy a node's memory on request: drop the page cache and compact.

A node whose free memory is in pieces too small for the GPU driver can fail to
start an engine with memory free (see ``memory_shape``). Dropping the page
cache and asking the kernel to compact folds the pieces back; measured on a
GB10 through the helper, that took 2.0 s and moved the sum of the blocks of
1 MiB or more from 475 MiB to about 820 MiB, and the engine that had died
twice then got past its context. A build on the node ate the gain within a minute, so this is done by
hand or directly before a start, never on a schedule.

It is the agent's own ``CompactMemory`` operation, which writes through the
helper first and the sudo rule second; there is no new operation and no shell.
This module adds what a person needs around it: one tidy at a time per node, a
deadline, the answer in words (what was done, by which path, the shape before
and after), an event in the log, and the difference between *failed* and *not
confirmed* (the helper took the request and never answered: the write may have
happened).

What is not measured is what this does to an engine that is serving under
load. The answer says which runs are on the node, so a caller can say so.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from spark_pulse import tools
from spark_pulse.agent import checks as node_checks
from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason, agent_too_old
from spark_pulse.tools import memory_shape, placement
from spark_pulse.tools.backends.docker import compaction

from spark_pulse.tools.redaction import failure_line

logger = logging.getLogger(__name__)

#: How long the node may take: above the helper's own 30 s, so the helper's
#: answer (including its own "I could not") arrives before this gives up. The
#: measured tidy took two seconds. A node that has not answered in this long is
#: not confirmed, not failed.
DEADLINE_SECONDS = 35.0

#: How long the node may still be writing after a request that was not
#: confirmed: the sudo fallback allows 60 s for each of its two writes (drop
#: the cache, compact). The node stays locked until then, from the send.
WRITE_WINDOW_SECONDS = 120.0

#: The shape reads before and after a tidy, and before an automatic one.
SHAPE_DEADLINE_SECONDS = 5.0

#: An occupied node is tidied automatically at most once in this long, whatever
#: run asks. A tidy by hand counts, and is never limited by it.
COOL_DOWN_SECONDS = 30 * 60.0

#: The outcomes. ``not_confirmed`` is its own word: the write may have happened.
TIDIED = "tidied"
NOT_CONFIRMED = "not_confirmed"
FAILED = "failed"


class TidyBusy(Exception):
    """A tidy is already running on this node."""


class TidyUnsupported(Exception):
    """This kind of node is not tidied (a Mac)."""


_running: set[str] = set()
#: Nodes that may still be writing after an unconfirmed tidy: id -> the
#: monotonic time the window closes.
_writing_until: dict[str, float] = {}
#: Per node key, when it was last tidied (by hand or automatically), and which
#: runs were already given an automatic tidy there. In this process only: a
#: control-plane restart forgets both, and the next start beside a run may
#: tidy once more.
_last_tidy: dict[str, float] = {}
_given: set[tuple[str, str]] = set()
_lock = threading.Lock()


def note_tidy(node_key: str, run_id: str = "") -> None:
    """Record a tidy of a node, for the automatic path's cool-down."""
    with _lock:
        _last_tidy[node_key] = time.monotonic()
        if run_id:
            if len(_given) > 1000:
                _given.clear()
            _given.add((run_id, node_key))


def cool_down_reason(node_key: str, run_id: str, label: str) -> str | None:
    """Why an automatic tidy of an occupied node must wait, or ``None``."""
    with _lock:
        if (run_id, node_key) in _given:
            return (
                f"{label} was already tidied for this run; a restart is not "
                "tidied again without someone asking"
            )
        last = _last_tidy.get(node_key)
    if last is not None:
        ago = time.monotonic() - last
        if ago < COOL_DOWN_SECONDS:
            return (
                f"{label} was tidied {ago / 60:.0f} min ago; an occupied node "
                f"is not tidied automatically twice within "
                f"{COOL_DOWN_SECONDS / 60:.0f} min"
            )
    return None


def _service(node: Any) -> Any:
    return tools.node_service.NodeServices()(tools.helper._node_ref(node))


#: What a reading is of: the zone the GPU driver allocates from (the trigger's
#: own basis), or, when no zone is available, the sum of every zone.
BASIS_ZONE_NORMAL = "zone_normal"
BASIS_ALL_ZONES = "all_zones"


def _shape(buddy: Any) -> dict[str, Any] | None:
    if buddy is None or not getattr(buddy, "page_size_bytes", 0):
        return None
    reading = memory_shape.unbroken_of(buddy.page_size_bytes, list(buddy.free_blocks))
    return {**reading, "basis": BASIS_ALL_ZONES} if reading else None


def read_shape(
    service: Any, timeout: float | None = SHAPE_DEADLINE_SECONDS
) -> dict[str, Any] | None:
    """The node's memory shape, read now through its agent's ``CheckNode``.

    Zone Normal on its own, the zone the trigger is judged in: ``{basis,
    no_unbroken_block, free_bytes, unbroken_bytes, unbroken_percent,
    largest_block_bytes}``. ``None`` when it cannot be read within ``timeout``
    (an agent too old, a node that does not answer): unknown is not "fine".
    """
    request = node_checks.CheckRequest(
        checks=[node_checks.MEMORY_SHAPE],
        shape_fragmented_below_percent=memory_shape.FRAGMENTED_BELOW_PERCENT,
        shape_min_free_bytes=memory_shape.MIN_FREE_BYTES,
        shape_huge_block_bytes=memory_shape.HUGE_BLOCK_BYTES,
    )
    try:
        reply = node_checks.NodeChecks.from_pb(
            service.check_node(request.to_pb(), timeout=timeout)
        )
    except Exception as exc:  # noqa: BLE001 - unreadable is not broken
        logger.debug("could not read the memory shape: %s", exc)
        return None
    found = reply.of_check(node_checks.MEMORY_SHAPE)
    if not found:
        return None
    finding = found[0]
    return {
        "basis": BASIS_ZONE_NORMAL,
        "no_unbroken_block": finding.reason == "memory_shape.no_unbroken_block",
        "free_bytes": int(finding.get("normal_free_bytes") or 0),
        "unbroken_bytes": int(finding.get("normal_unbroken_bytes") or 0),
        "unbroken_percent": float(finding.get("normal_unbroken_percent") or 0.0),
        "largest_block_bytes": int(finding.get("normal_largest_block_bytes") or 0),
    }


def _words(outcome: str, result: Any, reason: str) -> str:
    if outcome == TIDIED:
        did = compaction.what_was_done(result, True) or "tidied"
        return f"{did} (via {compaction.path_name(result)})"
    return reason


def tidy(node: Any) -> dict[str, Any]:
    """Tidy one node's memory and say what came of it.

    ``node`` is a registry record. Raises :class:`TidyBusy` while another tidy
    of the same node runs and :class:`TidyUnsupported` for a Mac. Everything
    else, a node that cannot be asked included, is an answer with ``status``
    ``failed`` or ``not_confirmed``, never an exception.
    """
    if tools.node_facts.is_mac(node.id):
        raise TidyUnsupported(
            "a Mac's memory is not tidied: it has no page cache to drop and "
            "no compaction to ask for"
        )
    with _lock:
        if node.id in _running:
            raise TidyBusy(f"memory on {node.name} is already being tidied")
        until = _writing_until.get(node.id, 0.0)
        left = until - time.monotonic()
        if left > 0:
            raise TidyBusy(
                f"the last tidy of {node.name} was not confirmed, so the node "
                f"may still be writing; try again in {left:.0f} s"
            )
        _writing_until.pop(node.id, None)
        _running.add(node.id)
    try:
        return _tidy(node)
    finally:
        with _lock:
            _running.discard(node.id)


def _after_send(exc: BaseException) -> bool:
    """Whether the request had been sent when this was raised: a deadline, a
    stream lost while the command was in flight. The write may have happened."""
    if isinstance(exc, NodeUnreachable):
        return exc.reason in (
            UnreachableReason.TIMED_OUT,
            UnreachableReason.DISCONNECTED,
        )
    if isinstance(exc, TimeoutError):
        return True
    # SyncNodeService's own wait ran out (the loop did not answer in time).
    return isinstance(exc, RuntimeError) and "did not answer within" in str(exc)


def _tidy(node: Any) -> dict[str, Any]:
    runs = placement.runs_on(node.address)
    started = time.monotonic()
    service = None
    result: Any = None
    reason = ""
    outcome = FAILED
    before_zone: dict[str, Any] | None = None
    after_zone: dict[str, Any] | None = None
    try:
        service = _service(node)
        before_zone = read_shape(service)
        result = service.compact_memory(True, True, timeout=DEADLINE_SECONDS)
    except Exception as exc:  # noqa: BLE001 - an answer, not an error
        if agent_too_old(exc):
            reason = "this node's agent is too old to tidy memory; update it"
        elif _after_send(exc):
            outcome = NOT_CONFIRMED
            reason = (
                f"{node.name} did not answer within {DEADLINE_SECONDS:g} s "
                "after the request was sent, so the write may have happened; "
                "read the memory again before trying once more"
            )
            with _lock:
                _writing_until[node.id] = started + WRITE_WINDOW_SECONDS
        else:
            reason = (
                f"{node.name} could not be asked "
                f"({failure_line(exc, 200)}); "
                "nothing is known to have been written"
            )
    else:
        via = compaction.via_of(result)
        written = bool(result.dropped_caches or result.compacted)
        if via == compaction.VIA_UNKNOWN:
            outcome = NOT_CONFIRMED
            reason = (
                "the helper did not answer in time, so the write may have "
                "happened; read the memory again before trying once more"
            )
        elif written:
            outcome = TIDIED
        else:
            message, _ = compaction.describe(node.name, result)
            reason = message.split(": ", 1)[-1]
    if outcome in (TIDIED, NOT_CONFIRMED):
        note_tidy(placement._node_key(node.address))
    if outcome == TIDIED and service is not None:
        after_zone = read_shape(service)
    seconds = round(time.monotonic() - started, 1)
    # Zone Normal, like the trigger, when both reads came; the reply's own
    # figures, summed over every zone, only when they did not.
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    if before_zone and after_zone:
        before, after = before_zone, after_zone
    else:
        before = _shape(getattr(result, "before", None)) if result is not None else None
        after = _shape(getattr(result, "after", None)) if result is not None else None
    answer: dict[str, Any] = {
        "node_id": node.id,
        "node": node.name,
        "status": outcome,
        "did": _words(outcome, result, reason) if outcome == TIDIED else "",
        "via": compaction.via_of(result) if result is not None else "none",
        "detail": reason or (getattr(result, "detail", "") or ""),
        "seconds": seconds,
        "before": before,
        "after": after,
        "runs": runs,
    }
    _log(node, answer)
    return answer


def _sentence(answer: dict[str, Any]) -> str:
    node = answer["node"]
    if answer["status"] == TIDIED:
        text = f"{node}: tidied memory, {answer['did']} in {answer['seconds']} s"
        before, after = answer["before"], answer["after"]
        if before and after:
            text += (
                f"; in blocks of 1 MiB or more {_gib(before['unbroken_bytes'])}"
                f" to {_gib(after['unbroken_bytes'])} "
                f"({_basis_words(after.get('basis'))})"
            )
        return text
    word = "not confirmed" if answer["status"] == NOT_CONFIRMED else "failed"
    return f"{node}: memory tidy {word}: {answer['detail']}"


def _basis_words(basis: Any) -> str:
    return "every zone summed" if basis == BASIS_ALL_ZONES else "zone Normal"


def _gib(value: int) -> str:
    return f"{value / 1024**3:.1f} GiB"


def _log(node: Any, answer: dict[str, Any]) -> None:
    """One event in the log, and the frame a node page listens for. Never raises."""
    try:
        from spark_pulse.sse import _get_event_broadcaster
        from spark_pulse.tools import event_log
        from spark_pulse.tools.backends.docker import state
        from spark_pulse.tools.events import DeploymentEvent, EventType
        import asyncio

        event = DeploymentEvent(
            event_type=EventType.NODE_MEMORY_TIDIED,
            resource=node.id,
            resource_type="node",
            message=_sentence(answer),
            metadata={
                "node": node.name,
                "status": answer["status"],
                "via": answer["via"],
                "seconds": answer["seconds"],
                "runs": answer["runs"],
            },
        )
        event_log.record(event)
        loop = state._loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(_get_event_broadcaster().emit(event), loop)
    except Exception:  # noqa: BLE001
        logger.debug("could not log the tidy of %s", node.id, exc_info=True)
