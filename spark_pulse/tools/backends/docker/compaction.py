"""Compact each node's free memory before a run's first rank starts.

A node that has been up for days holds most of its free memory in small
fragments, and an engine that wants large contiguous mappings can start badly
(or not at all) beside gigabytes reported free. Dropping the page cache and
asking the kernel to compact (``CompactMemory`` on the node's agent) folds them
back; one operator measured free memory in blocks of 2 MiB or more going from
25 GiB to 80 GiB on a stopped node.

Three rules, all of them about not making a launch worse:

* **A node somebody else is serving on is skipped.** Dropping caches and
  compacting stall every process on the node, and a serving engine on it would
  feel that as a hiccup. "Occupied" is :func:`placement._occupied_nodes` — the
  one rule the port choice and the memory budget read — less this run's own
  record, which is written before it starts.
* **It never fails the deploy.** A node whose agent is too old, whose sudoers
  rule is missing, that times out or cannot be asked gets an event saying why
  and the run goes on. The setting is an optimisation; refusing a launch for it
  would be the optimisation making things worse.
* **Every node answers for itself, over its own agent.** Nothing here touches
  this machine's ``/proc``; the control node is asked over loopback like any
  peer. The nodes are asked in parallel — compaction takes seconds each.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, wait
from functools import partial
from typing import Any, Callable

from spark_pulse.agent.errors import SUDO_RULE_MISSING, agent_too_old
from spark_pulse.tools import memory_shape, placement
from spark_pulse.tools.backends.docker import state
from spark_pulse.tools.events import EventType

logger = logging.getLogger(__name__)

GIB = 1024**3

#: Which path did the writes (``MemoryCompaction.via``, #259).
VIA_HELPER = "helper"
VIA_SUDO = "sudo"
VIA_NONE = "none"
#: The helper took the request and never answered: the write may have happened.
VIA_UNKNOWN = "unknown"

#: What an operator does when neither path is there. The helper is the way
#: forward; the sudo drop-in is what older installs have (kept until #301).
NO_PATH_REMEDY = (
    "neither the privileged helper nor the sudo rule is available on this "
    "node; the node's doctor has a helper finding and installs it"
)


def via_of(result: Any) -> str:
    """The path a compaction answer names. An agent older than the field says
    nothing, and could only ever have used sudo."""
    said = getattr(result, "via", "")
    if said:
        return said
    # Empty is an agent older than the field, which could only have used sudo,
    # and only when something was written; a new agent never sends it empty.
    written = getattr(result, "dropped_caches", False) or getattr(
        result, "compacted", False
    )
    return VIA_SUDO if written else VIA_NONE


#: How a path reads in a sentence.
_PATH_WORDS = {
    VIA_HELPER: "the helper",
    VIA_SUDO: "the sudo rule",
    VIA_NONE: "no path",
    VIA_UNKNOWN: "an unconfirmed path",
}


def path_name(result: Any) -> str:
    return _PATH_WORDS.get(via_of(result), via_of(result))


def what_was_done(result: Any, compact_asked: bool) -> str:
    """What the answer says happened, from what it says was written.

    Built from ``dropped_caches`` and ``compacted`` and never from what was
    asked: a launch that asked for both and got one says one.
    """
    done = []
    if _dropped(result):
        done.append("dropped the page cache")
    if compact_asked and getattr(result, "compacted", False):
        done.append("compacted")
    return " and ".join(done)


def _dropped(result: Any) -> bool:
    """Whether the answer says the page cache was dropped. One default for
    every reader: an answer that does not say it did not."""
    return bool(getattr(result, "dropped_caches", False))


def could_not_drop_caches(result: Any) -> str | None:
    """Why the page cache was not dropped, in a clause; ``None`` when it was.

    The memory gate's event says this when it asked for the cache to be
    dropped and it was not, so a launch that proceeds without the drop says so.
    """
    if _dropped(result):
        return None
    if via_of(result) == VIA_UNKNOWN:
        return "the helper did not answer in time, so the page cache may or may not have been dropped"
    detail = (getattr(result, "detail", "") or "").strip()
    if SUDO_RULE_MISSING in detail:
        return f"could not drop the page cache: {NO_PATH_REMEDY}"
    return "could not drop the page cache" + (f" ({detail})" if detail else "")


def _gib(value: int) -> str:
    return f"{value / GIB:.1f} GiB"


def _reading(buddy: Any) -> dict[str, Any] | None:
    """:func:`memory_shape.summarize` over a ``BuddyInfo`` message, if it has one."""
    if buddy is None or not getattr(buddy, "page_size_bytes", 0):
        return None
    return memory_shape.summarize(buddy.page_size_bytes, list(buddy.free_blocks))


def _failure_reason(exc: BaseException) -> str:
    """Why a node could not be asked, in words an operator can act on."""
    text = str(exc)
    if agent_too_old(exc):
        return "this node's agent is too old to compact memory; update it"
    return text[:300] or exc.__class__.__name__


def describe(label: str, result: Any) -> tuple[str, dict[str, Any]]:
    """The event message and metadata for one node's answer."""
    before = _reading(result.before)
    after = _reading(result.after)
    meta: dict[str, Any] = {
        "node": label,
        "compacted": bool(result.compacted),
        "dropped_caches": bool(result.dropped_caches),
        "detail": result.detail,
        "via": via_of(result),
    }
    if before:
        meta["before_contiguous_bytes"] = before["contiguous_bytes"]
        meta["before_free_bytes"] = before["free_bytes"]
    if after:
        meta["after_contiguous_bytes"] = after["contiguous_bytes"]
        meta["after_free_bytes"] = after["free_bytes"]

    detail = (result.detail or "").strip()
    if SUDO_RULE_MISSING in detail:
        return (
            f"{label}: memory was not compacted; {NO_PATH_REMEDY}",
            meta,
        )
    if "no new privileges" in detail or "is owned by uid 65534" in detail:
        # The control node's agent inherits the spark-pulse service's sandbox,
        # and units written before 2026-11 blocked sudo; rewriting the unit
        # is the whole fix.
        return (
            f"{label}: memory was not compacted; the spark-pulse service unit "
            "blocks sudo for the agent it runs; reinstall it with "
            "`spark-pulse install` (`--user` for a user service)",
            meta,
        )
    if via_of(result) == VIA_UNKNOWN:
        return (
            f"{label}: memory compaction was not confirmed; the helper did not "
            "answer in time and the write may have happened",
            meta,
        )
    if not result.compacted:
        suffix = f" ({detail})" if detail else ""
        return f"{label}: memory was not compacted{suffix}", meta
    via = f" (via {path_name(result)})"
    if before and after:
        return (
            f"{label}: {_gib(before['contiguous_bytes'])} → "
            f"{_gib(after['contiguous_bytes'])} free in blocks of 2 MiB or more"
            f"{via}",
            meta,
        )
    return f"{label}: memory compacted{via}", meta


def _in_parallel(
    work: dict[str, "partial[Any]"], deadline: float
) -> dict[str, tuple[Any, BaseException | None, bool]]:
    """Run each job on its own thread and wait at most ``deadline`` for all.

    Returns ``{key: (value, error, late)}``. A job still running at the
    deadline is ``late`` and is not waited for: its thread ends with the
    deadline it was given, and the launch goes on without it.
    """
    out: dict[str, tuple[Any, BaseException | None, bool]] = {}
    if not work:
        return out
    pool = ThreadPoolExecutor(max_workers=len(work), thread_name_prefix="native-tidy")
    futures = {pool.submit(job): key for key, job in work.items()}
    done, pending = wait(futures, timeout=deadline)
    pool.shutdown(wait=False, cancel_futures=True)
    for future, key in futures.items():
        if future in pending:
            out[key] = (None, None, True)
            continue
        try:
            out[key] = (future.result(), None, False)
        except Exception as exc:  # noqa: BLE001 - one node's failure is its own
            out[key] = (None, exc, False)
    return out


def compact_nodes(
    services: Callable[[str], Any],
    plan_obj: state.DeployPlan,
    busy: set[str],
    labels: Callable[[str], str],
    before: bool = True,
    beside: bool = False,
    read_shape: Callable[..., dict[str, Any] | None] | None = None,
) -> list[dict[str, Any]]:
    """Compact every distinct node of the run that may be compacted.

    ``busy`` is the set of node keys (``placement._node_key``) other runs
    occupy; ``labels`` names a node for the event. ``before`` is
    ``memory.compact_before_launch``: a node nothing else is on is compacted.
    ``beside`` is ``memory.compact_beside_runs``: a node another run is on is
    compacted too, once, but only when its memory read *now* (zone Normal) has
    practically no unbroken block (``no_unbroken_block``), where an engine may
    not start at all. A node that is merely fragmented, one whose shape cannot
    be read, and one tidied automatically within the last half hour (or for
    this same run already) are left alone. Returns one dict per node (``node``
    and a ``status`` of ``compacted``, ``failed``, ``late`` or ``skipped``).

    A launch never waits longer than the shape read
    (:data:`memory_tidy.SHAPE_DEADLINE_SECONDS`) plus the tidy
    (:data:`memory_tidy.DEADLINE_SECONDS`): a node still at it is an event, and
    the launch goes on. Publishes an event per node and raises nothing from
    asking a node.
    """
    from spark_pulse.tools import memory_tidy

    dep_id = plan_obj.deployment_id
    read = read_shape or memory_tidy.read_shape
    addresses: list[str] = []
    for rank_plan in plan_obj.rank_plans:
        if rank_plan.node not in addresses:
            addresses.append(rank_plan.node)

    outcomes: list[dict[str, Any]] = []
    ask: list[str] = []
    reasons: dict[str, str] = {}
    triggers: dict[str, dict[str, Any]] = {}
    occupied = [a for a in addresses if placement._node_key(a) in busy]
    for address in addresses:
        if address not in occupied and before:
            ask.append(address)

    if beside and occupied:
        reads = _in_parallel(
            {
                a: partial(read, services(a), memory_tidy.SHAPE_DEADLINE_SECONDS)
                for a in occupied
            },
            memory_tidy.SHAPE_DEADLINE_SECONDS + 1.0,
        )
    else:
        reads = {}
    for address in occupied:
        label = labels(address)
        shape, _, _late = reads.get(address, (None, None, False))
        if shape and shape.get("no_unbroken_block"):
            wait_reason = memory_tidy.cool_down_reason(
                placement._node_key(address), dep_id, label
            )
            if wait_reason:
                state.publish_event(
                    EventType.DEPLOYMENT_MEMORY_COMPACTED,
                    dep_id,
                    f"{label}: memory not tidied beside another run, " f"{wait_reason}",
                    {"node": label, "compacted": False, "skipped": True},
                )
                outcomes.append({"node": address, "status": "skipped"})
                continue
            ask.append(address)
            triggers[address] = shape
            reasons[address] = (
                "another run is on this node and its free memory in zone "
                "Normal has no block of 1 MiB or more, so an engine may not "
                "start there"
            )
            continue
        if before:
            state.publish_event(
                EventType.DEPLOYMENT_MEMORY_COMPACTED,
                dep_id,
                f"{label}: memory not compacted, another run is on this node",
                {"node": label, "compacted": False, "skipped": True},
            )
            outcomes.append({"node": address, "status": "skipped"})

    if not ask:
        return outcomes
    for address in ask:
        if address in reasons:
            # Counted when asked: a tidy that then fails is still not retried
            # on the next start without a person asking.
            memory_tidy.note_tidy(placement._node_key(address), dep_id)

    answers = _in_parallel(
        {
            a: partial(
                services(a).compact_memory, True, timeout=memory_tidy.DEADLINE_SECONDS
            )
            for a in ask
        },
        memory_tidy.DEADLINE_SECONDS + 1.0,
    )
    # The figures an event gives are zone Normal's, the trigger's own basis:
    # read again where a tidy beside a run was done.
    afters = _in_parallel(
        {
            a: partial(read, services(a), memory_tidy.SHAPE_DEADLINE_SECONDS)
            for a in reasons
            if answers[a][1] is None and not answers[a][2]
        },
        memory_tidy.SHAPE_DEADLINE_SECONDS + 1.0,
    )
    for address in ask:
        label = labels(address)
        result, exc, late = answers[address]
        why = reasons.get(address)
        if late:
            state.publish_event(
                EventType.DEPLOYMENT_MEMORY_COMPACTED,
                dep_id,
                f"{label}: memory tidy had not finished in "
                f"{memory_tidy.DEADLINE_SECONDS:g} s; the launch goes on and "
                "the write may still happen",
                {"node": label, "compacted": False, "late": True},
            )
            outcomes.append({"node": address, "status": "late"})
            continue
        if exc is not None:
            logger.warning("could not compact memory on %s: %s", label, exc)
            reason = _failure_reason(exc)
            state.publish_event(
                EventType.DEPLOYMENT_MEMORY_COMPACTED,
                dep_id,
                f"{label}: memory was not compacted ({reason})",
                {"node": label, "compacted": False, "detail": reason},
            )
            outcomes.append({"node": address, "status": "failed"})
            continue
        message, meta = describe(label, result)
        if why:
            trigger = triggers[address]
            now = afters.get(address, (None, None, False))[0]
            figures = ""
            if now and trigger.get("unbroken_bytes") is not None:
                figures = (
                    f" (zone Normal, blocks of 1 MiB or more: "
                    f"{_gib(trigger['unbroken_bytes'])} to "
                    f"{_gib(now.get('unbroken_bytes') or 0)})"
                )
            message = f"{message}; tidied beside another run because {why}{figures}"
            meta = {
                **meta,
                "beside_runs": True,
                "reason": "no_unbroken_block",
                "basis": "zone_normal",
                "before_unbroken_bytes": trigger.get("unbroken_bytes"),
                "after_unbroken_bytes": (now or {}).get("unbroken_bytes"),
            }
        state.publish_event(
            EventType.DEPLOYMENT_MEMORY_COMPACTED, dep_id, message, meta
        )
        outcomes.append(
            {
                "node": address,
                "status": "compacted" if result.compacted else "failed",
            }
        )
    return outcomes


def run(services: Callable[[str], Any], plan_obj: state.DeployPlan) -> None:
    """The deploy's call: read who else is where, name the nodes, compact.

    Wrapped whole so that nothing it does — reading the records, naming a node
    — can fail a launch.
    """
    from spark_pulse.config import config

    try:
        busy = placement.occupied_by_others(plan_obj.deployment_id)
        names, control = placement._node_labels()

        def label(address: str) -> str:
            return names.get(address) or address or control

        compact_nodes(
            services,
            plan_obj,
            busy,
            label,
            before=config.memory_compact_before_launch,
            beside=config.memory_compact_beside_runs,
        )
    except Exception:  # noqa: BLE001
        logger.exception("memory compaction before %s failed", plan_obj.deployment_id)
