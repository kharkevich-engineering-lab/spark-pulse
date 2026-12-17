"""Delete the files of a run's model that it no longer reads, once it is ready.

Some engines read a model's large files once: at a node's first start they
write a weight file of their own from them, and from then on open only the
small files and perhaps one shard. The rest sat on every node for good, and
the only way to have the space back was to delete files by hand, which left
the copy ``partial`` for ever. A recipe now names what a run still reads
(``keep_after_start``), and after a run of it has become ready the control
plane removes the rest itself and records the filter the way a filtered
download does (:func:`models.narrow_model`), so presence goes on calling the
copy ``verified`` and the copy stage before a start has nothing to send.

The rules:

* **Only after readiness was observed.** :func:`after_ready` is called from
  the two places a run's ``ready_at`` is written and nowhere else, so a run
  that failed, was stopped first or never answered deletes nothing.
* **Nothing about the run depends on it.** It runs on its own thread, never
  raises into the lifecycle, and a narrowing that is refused or fails is a
  warning on the run's timeline and on its record; the run keeps serving.
* **Only the model.** Never a repository the recipe's ``downloads`` names.
* **Not while another run uses the model.** Any other deployment that is not
  finished and reads the same repository (as its model, a repository its
  recipe's ``downloads`` names, or a draft or projector its arguments name)
  defers it to the next ready, and the question is asked again before each
  copy is touched.
* **No run starts beside it.** A run's start writes its record and then
  waits for the repository's lock (:func:`settle`), so a narrowing either saw
  the record and stopped, or finishes before the run reads a file. A run of
  another recipe is then refused on a copy narrowed to patterns that are not
  its own, rather than started on files that are gone.
* **Only the leader.** A process that is not the leader does nothing.
* **Only when the operator allows it.** With ``models.narrow_after_start``
  off nothing is deleted anywhere and nothing is said on the run or in the
  plan's warnings: the plan carries the recipe's ``keep_after_start`` as a
  field and nothing more.
* **Never beside a copy.** It holds the copy stage's lock on the repository
  (:func:`replication._repo_lock`) for as long as it runs.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from spark_pulse import tools
from spark_pulse.agent.leadership import LeadershipError
from spark_pulse.config import config
from spark_pulse.tools.backends.docker import replication, state
from spark_pulse.tools.events import EventType

logger = logging.getLogger(__name__)

#: A record in one of these has no engine reading the model.
FINISHED = ("stopped", "error")

_threads: dict[str, threading.Thread] = {}
_threads_lock = threading.Lock()


def patterns_of(plan_obj: state.DeployPlan) -> list[str]:
    """The plan's ``keep_after_start``, blanks dropped."""
    return [
        str(p).strip()
        for p in getattr(plan_obj, "keep_after_start", None) or []
        if str(p).strip()
    ]


def after_ready(plan_obj: state.DeployPlan) -> threading.Thread | None:
    """Start narrowing the run's model in the background. Never raises.

    Returns the thread, or ``None`` when the recipe keeps everything — which
    is every recipe without the key, and costs one attribute read.
    """
    try:
        if not patterns_of(plan_obj) or not config.models_narrow_after_start:
            return None
        model = str(plan_obj.model or "").strip()
        if not model or model == "unknown":
            return None
        thread = threading.Thread(
            target=_guarded,
            args=(plan_obj,),
            name=f"native-narrow-{plan_obj.deployment_id}",
            daemon=True,
        )
        with _threads_lock:
            _threads[plan_obj.deployment_id] = thread
        thread.start()
        return thread
    except Exception:  # noqa: BLE001 — readiness has been written; nothing undoes it
        logger.exception(
            "could not start narrowing for %s", getattr(plan_obj, "deployment_id", "")
        )
        return None


def wait(deployment_id: str, timeout: float | None = None) -> bool:
    """Wait for this run's narrowing to end. True when none is left running."""
    with _threads_lock:
        thread = _threads.get(deployment_id)
    if thread is None:
        return True
    thread.join(timeout)
    return not thread.is_alive()


def _guarded(plan_obj: state.DeployPlan) -> None:
    dep_id = plan_obj.deployment_id
    try:
        run(plan_obj)
    except LeadershipError as exc:
        logger.warning("narrowing for %s stops: %s", dep_id, exc)
    except Exception as exc:  # noqa: BLE001 — the run keeps serving whatever this was
        logger.exception("narrowing the model of %s failed", dep_id)
        try:
            _warn(
                dep_id, plan_obj.model, "", f"narrowing {plan_obj.model} failed: {exc}"
            )
        except LeadershipError as lost:
            logger.warning("narrowing for %s stops: %s", dep_id, lost)
    finally:
        with _threads_lock:
            if _threads.get(dep_id) is threading.current_thread():
                del _threads[dep_id]


def _model_of(record: dict[str, Any]) -> str:
    """The model a record's run serves, wherever the record says so."""
    intent_recipe = (record.get("intent") or {}).get("recipe") or {}
    return str(
        record.get("model")
        or (record.get("params") or {}).get("model")
        or intent_recipe.get("model")
        or ""
    ).strip()


def _repos_of(record: dict[str, Any]) -> set[str]:
    """Every other repository a record's run reads beside its model: the ones
    its recipe's ``downloads`` names and a draft or projector its arguments
    name (``recipe_fit.download_plan``, the rule the plan sized them by)."""
    repos = {
        str(d.get("repo") or "").strip().lower()
        for d in record.get("downloads") or []
        if isinstance(d, dict)
    }
    recipe = (record.get("intent") or {}).get("recipe")
    if isinstance(recipe, dict):
        try:
            parts = tools.recipe_fit.download_plan(recipe)
        except Exception as exc:  # noqa: BLE001 — what it reads stays the model
            logger.debug("could not read the repositories of %s: %s", record, exc)
            parts = []
        repos |= {str(p.get("repo") or "").strip().lower() for p in parts}
    repos.discard("")
    return repos


def others_using(model: str, deployment_id: str) -> list[str]:
    """Ids of the other deployments, not finished, that may be reading ``model``.

    One that names it as its model or as any other repository it reads
    (:func:`_repos_of`), and one that names no model at all (an adopted
    container): what it reads is unknown, and unknown is not "another model".
    Raises when the records cannot be read, for the same reason.
    """
    wanted = model.strip().lower()
    users: list[str] = []
    for record in tools.deployment_records.load() or []:
        if str(record.get("id")) == deployment_id:
            continue
        if str(record.get("status") or "") in FINISHED:
            continue
        named = _model_of(record).lower()
        if named == wanted or named in ("", "unknown") or wanted in _repos_of(record):
            users.append(str(record.get("id")))
    return users


def busy(model: str) -> bool:
    """Whether a narrowing (or a copy) holds ``model``'s repository now."""
    model = str(model or "").strip()
    return bool(model) and replication._repo_lock(model).locked()


def conflict(plan_obj: state.DeployPlan) -> str | None:
    """Why this run cannot start on the copy here, or ``None``.

    A copy a recipe's ``keep_after_start`` narrowed holds only that recipe's
    files: a run whose recipe keeps other files (or all of them) would start
    on files that are gone. Reads one marker; asks no node; never raises.
    """
    model = str(plan_obj.model or "").strip()
    if not model or model == "unknown":
        return None
    try:
        recorded = tools.models.narrowed_to(model)
    except Exception as exc:  # noqa: BLE001 — unknown is not a refusal
        logger.debug("could not read how %s was narrowed: %s", model, exc)
        return None
    if not recorded or sorted(set(recorded)) == sorted(set(patterns_of(plan_obj))):
        return None
    return (
        f"{model} was cut down to {', '.join(recorded)} by another recipe's "
        "keep_after_start, and this run may read files that are gone. Download "
        "the model again without patterns (Models), then deploy again"
    )


def settle(
    plan_obj: state.DeployPlan, cancelled: Callable[[], bool] = lambda: False
) -> str | None:
    """Wait out a narrowing of the run's model, then say whether it may start.

    Called by the start after its record is written, so a narrowing that asks
    about other runs from then on sees this one and stops; one already
    deleting holds the lock until it is done, which can be many minutes. The
    wait stamps the record's progress each poll, so the reconciler does not
    settle a waiting run as abandoned, and gives up as soon as ``cancelled``
    says a stop or delete came (the caller then sees the teardown). Returns
    :func:`conflict`'s reason, or ``None``.
    """
    model = str(plan_obj.model or "").strip()
    if not model or model == "unknown":
        return None
    lock = replication._repo_lock(model)
    while not lock.acquire(timeout=replication.LOCK_POLL_SECONDS):
        state.touch_progress(plan_obj.deployment_id)
        if cancelled():
            return None
    lock.release()
    return conflict(plan_obj)


def _stop_reason(model: str, deployment_id: str) -> str | None:
    """Why no copy may be touched right now, or ``None``."""
    from spark_pulse.tools import leadership

    if not leadership.is_leader():
        return "this control plane is not the leader"
    if not config.models_narrow_after_start:
        return "models.narrow_after_start was turned off"
    try:
        users = others_using(model, deployment_id)
    except LeadershipError:
        raise
    except Exception as exc:  # noqa: BLE001
        return f"the deployments could not be read ({exc})"
    if users:
        return (
            f"deployment {', '.join(users)} uses {model} too, or does not say "
            "which model it uses; it is narrowed after a start that finds no "
            "other run of it"
        )
    return None


def run(plan_obj: state.DeployPlan) -> dict[str, Any] | None:
    """Narrow the model of a run that is ready. The thread's body; see the module."""
    from spark_pulse.tools import leadership

    dep_id = plan_obj.deployment_id
    model = str(plan_obj.model or "").strip()
    patterns = patterns_of(plan_obj)
    if not patterns or not model or not config.models_narrow_after_start:
        return None
    if not leadership.is_leader():
        # Silently: whoever leads owns the run and its nodes.
        return None
    record = state.get_deployment(dep_id) or {}
    if not record.get("ready_at"):
        # Called for a run that never became ready: the one thing this must
        # never act on.
        return None
    reason = _stop_reason(model, dep_id)
    if reason:
        if _already_narrowed(model, patterns):
            # Another run of the same recipe already had it cut down: there is
            # nothing left to do, so nothing to warn about.
            logger.debug("%s: %s is already narrowed (%s)", dep_id, model, reason)
            return None
        _warn(dep_id, model, "", f"{model} was not narrowed: {reason}")
        return None

    def _notify(event: str, row: dict[str, Any]) -> None:
        where = _where(row)
        if event == "started":
            state.publish_event(
                EventType.MODEL_NARROW_STARTED,
                dep_id,
                f"narrowing {model} on {where} to {', '.join(patterns)}",
                {
                    "model": model,
                    "node": row.get("node") or "",
                    "patterns": patterns,
                    "bytes_expected": int(row.get("bytes_expected") or 0),
                },
            )
        elif row.get("state") == tools.models.NARROW_NARROWED:
            state.publish_event(
                EventType.MODEL_NARROW_COMPLETED,
                dep_id,
                f"narrowed {model} on {where}: "
                f"{replication._size(int(row.get('freed_bytes') or 0))} freed",
                {
                    "model": model,
                    "node": row.get("node") or "",
                    "patterns": patterns,
                    "freed_bytes": int(row.get("freed_bytes") or 0),
                    "files_removed": int(row.get("files_removed") or 0),
                    "note": str(row.get("reason") or ""),
                },
            )

    lock = replication._repo_lock(model)
    with lock:
        result = tools.models.narrow_model(
            model,
            patterns,
            nodes=replication.loading_peers(plan_obj),
            proceed=lambda: _stop_reason(model, dep_id),
            notify=_notify,
        )
    for row in result.get("copies") or []:
        if row.get("state") in (
            tools.models.NARROW_SKIPPED,
            tools.models.NARROW_FAILED,
        ):
            verb = "failed" if row["state"] == tools.models.NARROW_FAILED else "skipped"
            _warn(
                dep_id,
                model,
                str(row.get("node") or ""),
                f"narrowing {model} on {_where(row)} {verb}: {row.get('reason')}",
            )
    return result


def _already_narrowed(model: str, patterns: list[str]) -> bool:
    """Whether the copy here was cut down to exactly these patterns."""
    try:
        recorded = tools.models.narrowed_to(model)
    except Exception:  # noqa: BLE001 — unknown reads as "not yet"
        return False
    return bool(recorded) and sorted(set(recorded)) == sorted(set(patterns))


def _where(row: dict[str, Any]) -> str:
    return str(row.get("node") or "") or "the control node"


def _warn(dep_id: str, model: str, node: str, message: str) -> None:
    """A warning on the run's timeline and its record. Never its state."""
    logger.warning("%s: %s", dep_id, message)
    try:
        state.publish_event(
            EventType.MODEL_NARROW_SKIPPED,
            dep_id,
            message,
            {"model": model, "node": node},
        )
    except Exception:  # noqa: BLE001 — a note, not the outcome
        logger.debug("could not publish the narrowing warning for %s", dep_id)
    try:
        record = state.get_deployment(dep_id) or {}
        warnings = [str(w) for w in record.get("warnings") or []]
        if message in warnings:
            return
        state._update_record(
            dep_id,
            only_if=lambda r: str(r.get("status")) == "running",
            warnings=[*warnings, message],
        )
    except LeadershipError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.debug("could not note the narrowing warning on %s: %s", dep_id, exc)


def plan_warning(plan_obj: state.DeployPlan) -> str | None:
    """What a deploy of this plan will delete, said before it is made.

    One sentence for the plan's ``warnings``, or ``None``: when the recipe
    keeps everything, when the operator has turned narrowing off, and when the
    copy on this machine already carries the filter (the nodes then carry it
    too, or are sent that copy). Reads a marker and a manifest on this
    machine; asks no node, and never raises.
    """
    patterns = patterns_of(plan_obj)
    model = str(plan_obj.model or "").strip()
    if not patterns or not model or model == "unknown":
        return None
    if not config.models_narrow_after_start:
        return None
    try:
        pending = tools.models.narrow_pending(model, patterns)
    except Exception as exc:  # noqa: BLE001 — unknown is said as unknown
        logger.debug("could not tell what narrowing %s would delete: %s", model, exc)
        pending = {"pending": True, "bytes": None}
    if not pending.get("pending"):
        return None
    size = pending.get("bytes")
    amount = f", about {replication._size(int(size))} on each" if size else ""
    return (
        f"once this run is ready, every file of {model} that matches none of "
        f"{', '.join(patterns)} is deleted from the run's nodes and the control "
        f"node{amount} (the recipe's keep_after_start); the model has to be "
        "downloaded again to get them back"
    )
