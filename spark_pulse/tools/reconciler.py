"""Converging what the operator asked for with what the nodes have.

Every mutating call used to do the work on the request's own thread: a delete
stopped every rank, head first, waiting on each node in turn, and only then
answered. On one machine that is fast enough to look synchronous. On four it is
as slow as the slowest node, and on a node that has stopped answering it is as
slow as the transport timeout — with the browser holding a spinner over a
decision that was already made.

So the request records the *intent* and returns, and this thread makes it true.

Two states, kept apart on purpose:

* ``status`` is the lifecycle — running, pulling, stopped, error. It answers
  "what is this deployment".
* ``sync`` is convergence — ``in_sync``, ``in_progress``, ``deleting``,
  ``unknown``. It answers "has what you asked for happened yet".

An operator reads both: *running · in sync* and *running · deleting* are
different situations, and collapsing them into one word is what makes a UI
that says "stopped" about a container still holding 90 GB of VRAM.

``unknown`` is the third state this codebase keeps insisting on. A node that
cannot be asked has not said no. The reconciler leaves the record alone and
says so, rather than inferring a state from silence — the same rule
``native_runtime.list_deployments`` follows for ranks it could not enumerate.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from spark_pulse.logging_setup import resolved, warn_once
from spark_pulse import tools
from spark_pulse.tools import leadership
from spark_pulse.tools.events import EventType
from spark_pulse.tools import run_state

logger = logging.getLogger(__name__)


def _publish(event: EventType, deployment_id: str, message: str) -> None:
    """Emit on the deployment stream the UI is already listening to.

    Imported at call time rather than at module scope: ``native_runtime``
    imports this module's constants, and the publisher lives there.
    """
    from spark_pulse.tools.native_runtime import publish_event

    try:
        publish_event(event, deployment_id, message)
    except Exception as exc:  # pragma: no cover — a stream nobody is reading
        logger.debug("could not publish %s for %s: %s", event, deployment_id, exc)


#: Settled: the nodes hold what the record says they hold.
SYNC_OK = "in_sync"
#: A change is being applied — starting, stopping, pulling.
SYNC_IN_PROGRESS = "in_progress"
#: Removal was asked for; the containers are not gone yet.
SYNC_DELETING = "deleting"
#: A node could not be asked. Not a failure, and not a state to act on.
SYNC_UNKNOWN = "unknown"

SYNC_STATES = (SYNC_OK, SYNC_IN_PROGRESS, SYNC_DELETING, SYNC_UNKNOWN)

#: What an in-progress record is being changed *into*.
#:
#: Stopping a running deployment and clearing a finished one out of history are
#: different operations that happen to share a verb in the UI and a method on
#: the router. Only the second one drops the record, so the reconciler cannot
#: work out which was asked for from the state alone. A record marked
#: ``deleting`` needs no intent: that state only ever means the record goes.
INTENT_STOP = "stop"

#: How often the loop sweeps. Fast enough that a delete looks immediate, slow
#: enough that a four-node cluster is not being interrogated continuously.
SWEEP_INTERVAL_SECONDS = 5.0

#: How often a ``running`` run is asked whether its engine is still there
#: (#354). Readiness is observed once, and the engine is an ``exec`` in a
#: keepalive container, so without this a run whose engine died stays
#: *running* for ever. Each pass is one process-table read per rank.
LIVENESS_INTERVAL_SECONDS = 15.0

#: How many runs are asked at once, and the longest one pass waits for them.
LIVENESS_WORKERS = 4
LIVENESS_PASS_SECONDS = 20.0

#: Starts the ``sync_reason`` of an unknown the liveness pass set, so a later
#: healthy pass clears only its own (#354).
LIVENESS_REASON_PREFIX = "liveness: "


#: When each run's liveness was last asked about, as epoch seconds. In memory:
#: it says whether *this* process's loop is looking, which is the question.
_liveness_seen: dict[str, float] = {}


def liveness_checked_at(deployment_id: str) -> str | None:
    """When the liveness loop last looked at a run, as an ISO time, or ``None``
    when it has not (a run that is not ready, or a loop that has not come
    round yet)."""
    seen = _liveness_seen.get(deployment_id)
    if seen is None:
        return None
    return datetime.fromtimestamp(seen, timezone.utc).isoformat()


def sync_state(record: dict[str, Any]) -> str:
    """The convergence state of one record, defaulting to settled.

    Records written before this existed carry no ``sync`` field. They are
    settled by definition: whatever the control plane last did to them
    finished on the request's own thread.
    """
    value = str(record.get("sync") or SYNC_OK)
    return value if value in SYNC_STATES else SYNC_OK


def mark(
    deployment_id: str,
    state: str,
    reason: str = "",
    intent: str | None = None,
) -> dict[str, Any] | None:
    """Record an intent and return at once.

    The caller has decided; this makes the decision visible to every reader
    before any node has been asked anything. Marking without an ``intent``
    clears whatever the last one was, which is how a settled record stops
    carrying the change it has finished making.
    """
    if state not in SYNC_STATES:
        raise ValueError(f"unknown sync state: {state}")
    with tools.deployment_records.transaction():
        current = tools.deployment_records.get(deployment_id)
        if (
            current is not None
            and str(current.get("sync") or "") == state
            and str(current.get("sync_reason") or "") == reason
            and str(current.get("sync_intent") or "") == (intent or "")
        ):
            # Said already. A stop that is waiting on a node is marked again by
            # every sweep, and a timeline that repeats the same line every five
            # seconds pushes the run's history out of the log.
            return current
        updated = tools.deployment_records.update(
            deployment_id, sync=state, sync_reason=reason, sync_intent=intent or ""
        )
    if updated is not None:
        _publish(EventType.DEPLOYMENT_SYNC, deployment_id, reason or f"sync: {state}")
    return updated


class Reconciler:
    """One background thread converging every unsettled deployment.

    Modelled on :class:`~spark_pulse.tools.engine_metrics.MetricsSampler`,
    including the part that matters: it discovers its subjects on every sweep
    rather than being told about them, so nothing has to remember to register
    a deployment when it is created or unregister it when it is deleted.
    """

    def __init__(
        self,
        interval: float = SWEEP_INTERVAL_SECONDS,
        services: Callable[[str], Any] | None = None,
    ):
        self._interval = interval
        self._services = services
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: Set for tests and diagnostics: how many sweeps have completed.
        self.sweeps = 0
        self._liveness_thread: threading.Thread | None = None
        self._probing: set[str] = set()
        self._probing_lock = threading.Lock()

    # -- lifecycle ------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if (
                self._thread is not None
                and self._thread.is_alive()
                and not self._stop.is_set()
            ):
                return
            # A fresh Event for these loops, so one that is still winding down
            # after a stop that timed out can never be revived by this start.
            stop = threading.Event()
            self._stop = stop
            self._thread = threading.Thread(
                target=self._loop, args=(stop,), name="reconciler", daemon=True
            )
            self._thread.start()
            # Probing nodes can be slow; it must never hold up a stop or a
            # delete, so it has a thread of its own (#354).
            self._liveness_thread = threading.Thread(
                target=self._liveness_loop,
                args=(stop,),
                name="liveness",
                daemon=True,
            )
            self._liveness_thread.start()
        logger.info("Reconciler started (sweeping every %.0fs)", self._interval)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
            liveness = self._liveness_thread
        for running in (thread, liveness):
            if running is not None:
                running.join(timeout=5)
        with self._lock:
            # Keep the handle of one that is still winding down: `running`
            # must not claim a stopped reconciler while a thread is alive.
            if thread is not None and not thread.is_alive():
                self._thread = None
            if liveness is not None and not liveness.is_alive():
                self._liveness_thread = None

    def nudge(self) -> None:
        """Sweep now rather than at the next tick.

        A delete on one healthy node should still look instant. Waiting a full
        interval to start work the operator has already asked for would make
        the asynchronous version feel slower than the synchronous one it
        replaced, which is how a good change gets reverted.
        """
        self._wake.set()

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.sweep()
                leadership.loop_pass("reconciler")
            except leadership.LeadershipError as exc:
                # A write yielded to the lease's renewal, or this process is no
                # longer the leader: not a failure, the next sweep (or the lease
                # stopping this loop) settles it.
                logger.debug("a sweep was refused by the lease: %s", exc)
            except Exception as exc:  # pragma: no cover — the loop must not die
                leadership.loop_failed("reconciler", exc)
                warn_once(
                    logger,
                    ("sweep", "reconciler"),
                    "Reconciliation sweep failed: %s",
                    exc,
                )
            self._wake.wait(self._interval)
            self._wake.clear()

    # -- the work -------------------------------------------------------------

    def sweep(self) -> list[dict[str, Any]]:
        """Advance every record that is not settled. Returns what it touched."""
        touched: list[dict[str, Any]] = []
        for record in tools.deployment_records.load() or []:
            # One run converged, the next begins: a sweep over several runs that
            # each take a while to stop is working, not stuck.
            leadership.loop_progress("reconciler")
            state = sync_state(record)
            if state == SYNC_OK:
                continue
            try:
                result = self._converge(record, state)
            except leadership.WriteContended as exc:
                # The lease row was busy: this record waits for the next sweep
                # and the others go on. Losing the lease (NotLeader) still ends
                # the whole sweep.
                logger.debug("%s deferred: %s", record.get("id"), exc)
                continue
            if result is not None:
                touched.append(result)
        self.sweeps += 1
        return touched

    def _liveness_loop(self, stop: threading.Event) -> None:
        # Wait first: a control plane that has only just started has not yet
        # reconciled its records, and a pass over them says nothing useful.
        while not stop.wait(LIVENESS_INTERVAL_SECONDS):
            try:
                self.check_liveness()
            except leadership.LeadershipError as exc:
                logger.debug("a liveness pass was refused by the lease: %s", exc)
            except Exception as exc:  # pragma: no cover — the loop must not die
                logger.warning("Liveness pass failed: %s", exc)

    @staticmethod
    def _mark_if_unchanged(
        deployment_id: str, state: str, reason: str = ""
    ) -> dict[str, Any] | None:
        """:func:`mark`, unless a stop or delete has been recorded meanwhile.

        Checked inside the record store's mutex, the same one the stop's own
        write takes, so a probe that returns after a slow node cannot write
        over an intent that landed while it waited.
        """
        with tools.deployment_records.transaction():
            current = tools.deployment_records.get(deployment_id)
            if (
                current is None
                or current.get("status") != "running"
                or current.get("sync_intent")
                or current.get("sync") in (SYNC_IN_PROGRESS, SYNC_DELETING)
            ):
                return None
            return mark(deployment_id, state, reason)

    def check_liveness(self) -> list[dict[str, Any]]:
        """Ask every ``running`` run whether its engine is still there (#354).

        *Dead* is evidence and the backend has already moved the run to
        ``error``. *Could not ask* keeps the phase and sets ``sync`` to
        ``unknown`` with the reason, which is what ``phase_verified: false``
        reads; the next pass that gets an answer settles it again. Unknown is
        not dead.

        Runs are asked a few at a time, each on its own thread, and the pass
        waits at most :data:`LIVENESS_PASS_SECONDS` for them: one slow node
        delays its own run, not the rest. A run still being asked when the
        pass gives up is left to finish and skipped by the next pass.
        """
        ids = [
            str(r.get("id"))
            for r in tools.deployment_records.load() or []
            if r.get("id")
            and r.get("status") == "running"
            and r.get("sync") not in (SYNC_IN_PROGRESS, SYNC_DELETING)
        ]
        # Late workers of an earlier pass insert while this one prunes, so it
        # walks a snapshot.
        wanted = set(ids)
        for gone in [k for k in list(_liveness_seen) if k not in wanted]:
            _liveness_seen.pop(gone, None)
        touched: list[dict[str, Any]] = []
        done: list[threading.Event] = []
        slots = threading.Semaphore(LIVENESS_WORKERS)
        results_lock = threading.Lock()

        def _ask(deployment_id: str, finished: threading.Event) -> None:
            try:
                found = self._check_one(deployment_id)
                if found is not None:
                    with results_lock:
                        touched.append(found)
            finally:
                with self._probing_lock:
                    self._probing.discard(deployment_id)
                slots.release()
                finished.set()

        deadline = time.monotonic() + LIVENESS_PASS_SECONDS
        for deployment_id in ids:
            with self._probing_lock:
                if deployment_id in self._probing:
                    continue  # an earlier pass is still waiting on its node
                self._probing.add(deployment_id)
            if not slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
                with self._probing_lock:
                    self._probing.discard(deployment_id)
                break
            finished = threading.Event()
            done.append(finished)
            threading.Thread(
                target=_ask, args=(deployment_id, finished), daemon=True
            ).start()
        for finished in done:
            finished.wait(max(0.0, deadline - time.monotonic()))
        with results_lock:
            return list(touched)

    def _check_one(self, deployment_id: str) -> dict[str, Any] | None:
        """One run's liveness, and the record change it led to, if any."""
        try:
            result = tools.deploy_dispatch.check_liveness(deployment_id)
        except leadership.WriteContended as exc:
            logger.debug("liveness of %s deferred: %s", deployment_id, exc)
            return None
        except leadership.LeadershipError as exc:
            logger.debug("liveness of %s refused by the lease: %s", deployment_id, exc)
            return None
        except Exception as exc:  # noqa: BLE001 — a backend that would not answer
            warn_once(
                logger,
                ("liveness", deployment_id),
                "liveness of %s failed: %s",
                deployment_id,
                exc,
            )
            return None
        resolved(("liveness", deployment_id))
        verdict = result.get("verdict")
        if verdict != "skip":
            _liveness_seen[deployment_id] = time.time()
        # Judged against the record as it is *now*: the probe may have been
        # slow and a stop may have been recorded since the list was read.
        current = tools.deployment_records.get(deployment_id) or {}
        if verdict == "dead":
            return {"id": deployment_id, "error": True}
        if verdict == "unknown":
            # The reason is stable text (counts and exception detail go to the
            # log), and a write happens only when it changes, so a silent node
            # costs one write rather than one per pass.
            stored = LIVENESS_REASON_PREFIX + str(result.get("reason") or "")
            if (
                current.get("sync") != SYNC_UNKNOWN
                or current.get("sync_reason") != stored
            ):
                return self._mark_if_unchanged(deployment_id, SYNC_UNKNOWN, stored)
        elif (
            verdict == "alive"
            and current.get("sync") == SYNC_UNKNOWN
            and str(current.get("sync_reason") or "").startswith(LIVENESS_REASON_PREFIX)
        ):
            # Only an unknown this pass set: the sweeper's "a node could not
            # be asked" is its own to clear.
            return self._mark_if_unchanged(deployment_id, SYNC_OK)
        return None

    def _converge(self, record: dict[str, Any], state: str) -> dict[str, Any] | None:
        deployment_id = str(record.get("id") or "")
        if not deployment_id:
            return None
        if state == SYNC_DELETING:
            return self._finish_delete(deployment_id)
        if state == SYNC_IN_PROGRESS:
            if str(record.get("sync_intent") or "") == INTENT_STOP:
                return self._finish_stop(deployment_id)
            return self._settle(deployment_id, record)
        return None

    def _finish_stop(self, deployment_id: str) -> dict[str, Any] | None:
        """Stop the containers and keep the record.

        A stop is not a removal. The record of a finished run is history an
        operator reads — which ports it held, which ranks came up, why it
        ended — and dropping it here would delete the very thing they asked to
        stop.
        """
        try:
            result = tools.deploy_dispatch.stop_deployment(deployment_id)
        except leadership.LeadershipError:
            raise  # not a node that would not answer: the lease, handled by the loop
        except Exception as exc:  # noqa: BLE001 — a node that would not answer
            logger.debug("stop of %s did not complete: %s", deployment_id, exc)
            return mark(
                deployment_id,
                SYNC_IN_PROGRESS,
                f"waiting on a node: {exc}",
                INTENT_STOP,
            )

        if result is None:
            # Removed underneath us — nothing left to converge.
            return {"id": deployment_id, "deleted": True}
        if result.get("orphans"):
            # A rank on a node that would not answer was never confirmed gone.
            # Calling this settled would free the deployment's ports while a
            # container may still hold them — the same orphan bug `_finish_delete`
            # guards against. Keep the stop in flight so the next sweep, and the
            # orphan reaper behind it, tries again.
            return mark(
                deployment_id,
                SYNC_IN_PROGRESS,
                "waiting for a rank whose container could not be confirmed gone",
                INTENT_STOP,
            )
        return mark(deployment_id, SYNC_OK)

    def _finish_delete(self, deployment_id: str) -> dict[str, Any] | None:
        """Tear the ranks down and drop the record once nothing is left.

        `delete_deployment` already refuses to drop a record whose ranks are
        outstanding — dropping it would free that node's ports on inference
        while a container still holds them. Here that refusal is not an error:
        it is why the sweep runs again.
        """
        try:
            gone = tools.deploy_dispatch.delete_deployment(deployment_id)
        except leadership.LeadershipError:
            raise
        except Exception as exc:  # noqa: BLE001 — a node that would not answer
            logger.debug("delete of %s did not complete: %s", deployment_id, exc)
            return mark(deployment_id, SYNC_DELETING, f"waiting on a node: {exc}")

        if gone:
            tools.engine_metrics.forget(deployment_id)
            _publish(
                EventType.DEPLOYMENT_DELETED, deployment_id, "removed from every node"
            )
            return {"id": deployment_id, "deleted": True}

        # Still here: some rank could not be confirmed gone. The record keeps
        # its ports and its orphan list, and says what it is waiting for.
        return mark(
            deployment_id,
            SYNC_DELETING,
            "waiting for a rank whose container could not be confirmed gone",
        )

    def _settle(
        self, deployment_id: str, record: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Ask the nodes what is actually running, then stop saying in-progress.

        The question is the one `native_runtime.list_deployments` already asks
        at startup — every node through its own agent, the control node over
        loopback. What is new is asking it on a timer, so a deployment that
        finished starting stops reading as in-flight without an operator
        reloading the page.

        A record the pull thread still owns is left untouched: reconciling it
        now would mark it stopped on a container the pull has not created yet,
        so the pulling/pending check comes *before* the reconcile, not only
        after it.
        """
        if run_state.is_pulling(record):
            # Still genuinely in flight: the pull thread owns this one and
            # will settle the record itself.
            return None

        try:
            tools.deploy_dispatch.list_deployments()
        except leadership.LeadershipError:
            raise
        except Exception as exc:  # noqa: BLE001 — an unreachable node
            logger.debug("could not settle %s: %s", deployment_id, exc)
            return mark(
                deployment_id, SYNC_UNKNOWN, f"a node could not be asked: {exc}"
            )

        current = tools.deployment_records.get(deployment_id)
        if current is None:
            return {"id": deployment_id, "deleted": True}
        if run_state.is_pulling(current):
            return None
        return mark(deployment_id, SYNC_OK)


# ── The process-wide reconciler ──────────────────────────────────────────────

_reconciler: Reconciler | None = None
_reconciler_lock = threading.Lock()


def get_reconciler() -> Reconciler:
    global _reconciler
    with _reconciler_lock:
        if _reconciler is None:
            _reconciler = Reconciler()
        return _reconciler


def start_reconciler() -> Reconciler:
    reconciler = get_reconciler()
    reconciler.start()
    return reconciler


def stop_reconciler() -> None:
    global _reconciler
    with _reconciler_lock:
        reconciler = _reconciler
        _reconciler = None
    if reconciler is not None:
        reconciler.stop()


def nudge() -> None:
    """Ask the running reconciler to sweep now, if there is one.

    Safe to call when nothing is running: a CLI process that deletes a
    deployment has no reconciler, and the next control plane to start will
    sweep the record it left behind.
    """
    with _reconciler_lock:
        reconciler = _reconciler
    if reconciler is not None:
        reconciler.nudge()


__all__ = [
    "SWEEP_INTERVAL_SECONDS",
    "SYNC_DELETING",
    "SYNC_IN_PROGRESS",
    "SYNC_OK",
    "SYNC_STATES",
    "SYNC_UNKNOWN",
    "INTENT_STOP",
    "Reconciler",
    "get_reconciler",
    "liveness_checked_at",
    "mark",
    "nudge",
    "start_reconciler",
    "stop_reconciler",
    "sync_state",
]
