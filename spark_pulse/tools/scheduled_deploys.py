"""Deployments waiting on a model that is still downloading.

An operator who deploys a recipe whose model is not on disk used to get a 400
naming the model and telling them to download it first. Everything they needed
existed — the catalogue, the download endpoint, the progress stream — and none
of it was joined up, so the answer to "the model is missing" was a sentence
rather than an offer.

This is the joining-up: the intent to deploy *once the model arrives* is
recorded, and something acts on it when the download finishes.

**Why the intent lives here and not in the browser.** The obvious
implementation is a page that watches the download and fires the deploy when
it completes, and it is wrong for three reasons an operator will meet on the
first day: closing the tab loses a deployment they asked for; the Models page
is a different page and would have no idea a download had a deployment behind
it; and a 20 GB download outlives any particular browser session. A record
here is visible to every client, survives a restart, and can be cancelled from
wherever the operator happens to be looking.

**Reconciled, not only triggered.** The download thread calls a hook when it
finishes, which is the fast path. But a control plane that restarts mid-
download would never see that call, so :func:`reconcile` runs at startup and
settles every record against what is actually on disk now. The hook is an
optimisation; the reconcile is the guarantee — the same shape the deployment
records already use against container labels.
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, String, select, update
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope

logger = logging.getLogger(__name__)

__all__ = [
    "ScheduledDeploy",
    "STATUS_WAITING",
    "STATUS_DEPLOYING",
    "STATUS_DONE",
    "STATUS_FAILED",
    "STATUS_CANCELLED",
    "schedule",
    "get",
    "listing",
    "for_model",
    "AlreadyDeploying",
    "cancel",
    "on_download_finished",
    "reconcile",
]

#: Waiting for the model to arrive.
STATUS_WAITING = "waiting"
#: The model arrived and the deployment is being created.
STATUS_DEPLOYING = "deploying"
#: The deployment was created. Terminal.
STATUS_DONE = "done"
#: The download failed, or the deployment did. Terminal, with ``error`` set.
STATUS_FAILED = "failed"
#: The operator called it off. Terminal.
STATUS_CANCELLED = "cancelled"

_ACTIVE = (STATUS_WAITING, STATUS_DEPLOYING)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ScheduledDeploy(Base):
    """One deployment waiting on one model.

    ``request`` is the entire create body, verbatim. Storing the request rather
    than its parts is deliberate: the deploy that eventually runs must be the
    one the operator asked for, and a schema that names each field separately
    would silently drop whatever was added to the create API afterwards.
    """

    __tablename__ = "scheduled_deploys"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: The model being waited on, exactly as the plan resolved it.
    model: Mapped[str] = mapped_column(String(512), default="", index=True)
    #: The download this is waiting on, so cancelling can reach it.
    download_job_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    status: Mapped[str] = mapped_column(String(32), default=STATUS_WAITING, index=True)
    #: Operator-facing name of the deployment that will be created.
    name: Mapped[str] = mapped_column(String(255), default="")
    recipe_id: Mapped[str] = mapped_column(String(255), default="")
    request: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Set once the deployment exists, so the UI can link to it.
    deployment_id: Mapped[str] = mapped_column(String(128), default="")
    error: Mapped[str] = mapped_column(String(2048), default="")
    created_at: Mapped[str] = mapped_column(String(64), default="")
    finished_at: Mapped[str] = mapped_column(String(64), default="")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "model": self.model,
            "download_job_id": self.download_job_id,
            "status": self.status,
            "name": self.name,
            "recipe_id": self.recipe_id,
            "request": dict(self.request or {}),
            "deployment_id": self.deployment_id,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


#: Where a request keeps the other jobs of a multi-node download, so the
#: table needs no column for them. ``download_job_id`` stays the first.
JOBS_KEY = "_download_jobs"

#: Where the terminal state of each of those jobs is kept as it lands.
STATES_KEY = "_job_states"

#: Where a request keeps the repositories its jobs fetch beside the model:
#: the ones the recipe's ``downloads`` names that were missing. An entry that
#: has any is settled by its jobs' states alone, since the model being here
#: says nothing about them.
EXTRAS_KEY = "_extra_repos"


def extras_of(entry: dict[str, Any]) -> list[str]:
    """The repositories an entry's jobs fetch beside its model."""
    return [str(r) for r in (entry.get("request") or {}).get(EXTRAS_KEY) or [] if r]


def jobs_of(entry: dict[str, Any]) -> list[str]:
    """Every download job an entry waits on: the first, then any others."""
    ids = [str(j) for j in (entry.get("request") or {}).get(JOBS_KEY) or [] if j]
    first = str(entry.get("download_job_id") or "")
    if first and first not in ids:
        ids.insert(0, first)
    return ids


def schedule(
    *,
    model: str,
    download_job_id: str,
    request: dict[str, Any],
    download_job_ids: list[str] | None = None,
    extra_repos: list[str] | None = None,
) -> dict[str, Any]:
    """Record that ``request`` should be deployed once ``model`` is here.

    A multi-node run whose control node cannot take the download has one job
    per node (``download_job_ids``); the deploy waits for all of them. So it
    does for the jobs that fetch the repositories the recipe's ``downloads``
    names (``extra_repos``), which may be the only jobs when the model itself
    is already here.
    """
    request = dict(request)
    if download_job_ids and len(download_job_ids) > 1:
        request[JOBS_KEY] = list(download_job_ids)
    if extra_repos:
        request[EXTRAS_KEY] = list(extra_repos)
    entry = ScheduledDeploy(
        id=uuid.uuid4().hex[:12],
        model=model,
        download_job_id=download_job_id,
        status=STATUS_WAITING,
        name=str(request.get("name") or ""),
        recipe_id=str(request.get("recipe_id") or ""),
        request=dict(request),
        created_at=_now(),
    )
    from spark_pulse.tools import leadership

    with session_scope() as db:
        leadership.fence(db)  # a standby may not queue a deploy (503 NotLeader)
        db.add(entry)
        stored = entry.to_dict()
    logger.info(
        "deployment %r scheduled behind the download of %s (job %s)",
        stored["name"],
        model,
        download_job_id,
    )
    return stored


def get(entry_id: str) -> dict[str, Any] | None:
    with session_scope() as db:
        row = db.get(ScheduledDeploy, entry_id)
        return row.to_dict() if row is not None else None


def listing(*, active_only: bool = False) -> list[dict[str, Any]]:
    """Every scheduled deploy, newest first."""
    with session_scope() as db:
        rows = list(db.execute(select(ScheduledDeploy)).scalars())
    entries = [row.to_dict() for row in rows]
    if active_only:
        entries = [e for e in entries if e["status"] in _ACTIVE]
    return sorted(entries, key=lambda e: e["created_at"], reverse=True)


def for_model(model: str) -> list[dict[str, Any]]:
    """The active schedules waiting on one model.

    What the Models page asks so a download can say what it is *for* — a
    progress bar with no purpose attached is the thing this feature exists to
    stop showing. A schedule also waits on the repositories its recipe's
    ``downloads`` names, so it answers for those too.
    """
    return [
        e
        for e in listing(active_only=True)
        if e["model"] == model or model in extras_of(e)
    ]


class AlreadyDeploying(RuntimeError):
    """The model arrived and the run is being created: too late to call it off."""


def cancel(entry_id: str, *, cancel_download: bool = True) -> dict[str, Any] | None:
    """Call off a scheduled deploy, and by default the download behind it.

    ``cancel_download`` is a choice the caller has to make rather than an
    assumption, because the two are not the same wish: "do not deploy this"
    and "stop fetching 20 GB" usually travel together, but an operator who
    wants the model anyway must be able to keep it.

    Only a *waiting* entry can be cancelled. Once the model has arrived the run
    is being created and nothing here can take that back, so it raises
    :class:`AlreadyDeploying` rather than record ``cancelled`` for an entry the
    deploy then settles as ``done`` or ``failed``.
    """
    from spark_pulse import tools

    with session_scope() as db:
        row = db.get(ScheduledDeploy, entry_id)
        if row is None:
            return None
        # Only a waiting entry can be cancelled. The claim that starts the
        # deploy is a conditional UPDATE on ``waiting``, so this one is too:
        # whichever lands first wins, and the other is told.
        result = db.execute(
            update(ScheduledDeploy)
            .where(
                ScheduledDeploy.id == entry_id,
                ScheduledDeploy.status == STATUS_WAITING,
            )
            .values(status=STATUS_CANCELLED, finished_at=_now())
        )
        db.refresh(row)
        stored = row.to_dict()
        if not result.rowcount:
            if stored["status"] == STATUS_DEPLOYING:
                raise AlreadyDeploying(
                    f"scheduled deploy '{entry_id}' is already being created; it "
                    "cannot be called off now. Stop the run once it appears."
                )
            # Settled already, by another cancel or by itself: it is what it is.
            return stored

    if cancel_download:
        # Only when nothing else is waiting on the same download: two
        # deployments behind one model is a normal thing to ask for, and the
        # first cancellation must not take the second one's bytes with it.
        # Asked of every active schedule, not only this model's: a job that
        # fetches a repository two recipes both name is shared across models.
        for job_id in jobs_of(stored):
            others = [e for e in listing(active_only=True) if job_id in jobs_of(e)]
            if others:
                continue
            try:
                tools.models.cancel_download(job_id)
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("could not cancel download %s: %s", job_id, exc)
    return stored


def _finish(entry_id: str, status: str, **fields: Any) -> None:
    with session_scope() as db:
        row = db.get(ScheduledDeploy, entry_id)
        if row is None:
            return
        row.status = status
        row.finished_at = _now()
        for key, value in fields.items():
            setattr(row, key, value)


def _claim(entry_id: str) -> bool:
    """Take this entry for deploying. False if somebody already had it.

    A conditional UPDATE rather than a read followed by a write, because the
    read-then-write has a window: two control planes sharing one PostgreSQL
    both see ``waiting``, both proceed, and the operator gets two containers
    for one deployment they asked for once. The database decides instead —
    exactly one statement matches the row while it still says ``waiting``, and
    ``rowcount`` says whether it was ours.
    """
    with session_scope() as db:
        result = db.execute(
            update(ScheduledDeploy)
            .where(
                ScheduledDeploy.id == entry_id,
                ScheduledDeploy.status == STATUS_WAITING,
            )
            .values(status=STATUS_DEPLOYING)
        )
        return bool(result.rowcount)


def _deploy(entry: dict[str, Any]) -> None:
    """Create the deployment this entry was holding."""
    from spark_pulse import tools

    if not _claim(entry["id"]):
        return  # cancelled, already settled, or another instance took it

    request = dict(entry["request"])
    try:
        created = tools.deploy_dispatch.create_deployment(
            recipe_id=request.get("recipe_id", ""),
            name=request.get("name") or request.get("recipe_id", ""),
            params=request.get("params") or {},
            nodes=request.get("nodes"),
            engine=request.get("engine"),
            variant=request.get("variant"),
            model=request.get("model"),
            extra_args=request.get("extra_args") or [],
            allow_missing_model=False,
            skip_memory_fit=bool(request.get("skip_memory_fit", False)),
            placement=request.get("placement"),
        )
    except Exception as exc:  # noqa: BLE001 — any failure belongs on the record
        logger.warning("scheduled deploy %s failed: %s", entry["id"], exc)
        _finish(entry["id"], STATUS_FAILED, error=str(exc)[:2000])
        return
    deployment_id = str((created or {}).get("id") or "")
    _finish(entry["id"], STATUS_DONE, deployment_id=deployment_id)
    logger.info("scheduled deploy %s created deployment %s", entry["id"], deployment_id)


def _spawn_deploy(entry: dict[str, Any]) -> None:
    """Deploy on a thread of its own.

    Used by :func:`reconcile`, which runs during application startup: creating
    a deployment pulls an image and starts containers, and doing that inline
    would hold the control plane's startup — and every request to it — for as
    long as the pull takes. The download thread's hook needs none of this; it
    is already off the event loop and has nothing left to hold up.
    """
    threading.Thread(
        target=_deploy,
        args=(entry,),
        name=f"scheduled-deploy-{entry['id']}",
        daemon=True,
    ).start()


#: Serialises the read-modify-write of an entry's job states inside this
#: process; the row lock below does it across processes on a database that
#: honours one (SQLite does not, and does not need to).
_states_lock = threading.Lock()


def record_job_state(entry_id: str, job_id: str, status: str) -> dict[str, Any] | None:
    """Keep a job's terminal state on the entry that waits for it.

    The in-memory job table is cleared (Clear finished) and lost on restart;
    what the entry decided on has to outlive it. The row is locked for the
    read-modify-write so two jobs finishing together each keep their own.
    """
    with _states_lock, session_scope() as db:
        row = db.get(ScheduledDeploy, entry_id, with_for_update=True)
        if row is None:
            return None
        request = dict(row.request or {})
        states = dict(request.get(STATES_KEY) or {})
        states[job_id] = status
        request[STATES_KEY] = states
        row.request = request
        return row.to_dict()


def states_of(entry: dict[str, Any]) -> dict[str, str]:
    """The terminal states recorded on an entry, by job id."""
    return dict((entry.get("request") or {}).get(STATES_KEY) or {})


def on_download_finished(job: dict[str, Any]) -> None:
    """Hook called by the download thread when a job reaches a terminal state.

    Runs on that thread on purpose: it is the thread that just finished the
    work, it is already a daemon doing something long, and doing the deploy
    inline means the model cannot be deleted between "arrived" and "used".

    An entry acts only on **its own** jobs: a completed download of the same
    model by another route does not deploy it from here (``reconcile`` still
    notices a model that arrived any way at startup). Each job's terminal
    state is written to the entry as it lands, and readiness is read from the
    entry, never from the job table.
    """
    from spark_pulse.tools import leadership

    if not leadership.is_leader():
        # The hook is installed on every replica (a download can finish on a
        # standby), but only the leader deploys. What a standby skips is
        # settled by `reconcile()` when a replica takes the lease.
        return
    job_id = str(job.get("id") or "")
    status = str(job.get("status") or "")
    if not job_id or status not in ("completed", "failed", "cancelled"):
        return
    for entry in listing(active_only=True):
        if job_id not in jobs_of(entry):
            continue
        record_job_state(entry["id"], job_id, status)
        # Readiness is decided from the states as they stand *after* the
        # write, re-read, never from what this thread happened to see before
        # another job's write landed; ``_claim`` lets exactly one deploy.
        updated = get(entry["id"]) or entry
        if status == "completed":
            states = states_of(updated)
            if all(states.get(j) == "completed" for j in jobs_of(updated)):
                _deploy(updated)
        else:
            # One job failing or being cancelled settles the entry; a node
            # that finished still holds a verified copy.
            _finish(
                entry["id"],
                STATUS_FAILED if status == "failed" else STATUS_CANCELLED,
                error=str(job.get("error") or "")[:2000]
                or f"the download was {status}",
            )


def _lost(job_id: str) -> bool:
    """A job this process has no record of: it ran before a restart."""
    from spark_pulse import tools

    try:
        return tools.models.get_download(job_id) is None
    except Exception:  # pragma: no cover
        return True


def _present(model: str) -> bool:
    """Whether the model is here *and complete*.

    A cache entry that exists is not a model that arrived: a download cut off
    by a restart leaves half of one, and deploying on it fails in the engine
    minutes later with a message about a missing shard. A copy from the hub
    cache counts only when its snapshot verifies; a model from a local path
    has no manifest to verify against and counts as it always did. A copy that
    could not be verified is not present: unknown is not complete.
    """
    from spark_pulse import tools
    from spark_pulse.tools import hub_cache

    entry = tools.models.get_model(model)
    if entry is None:
        return False
    if entry.get("source") != "hf":
        return True
    try:
        report = tools.models.verify_local(model)
    except Exception as exc:  # noqa: BLE001 — a verdict that could not be had
        logger.debug("could not verify %s: %s", model, exc)
        return False
    return report.get("state") == hub_cache.STATE_VERIFIED


def _terminal(job_id: str) -> str:
    """A job's terminal status from the job table, or ``""`` if it is not one."""
    from spark_pulse import tools

    try:
        found = tools.models.get_download(job_id)
    except Exception:  # pragma: no cover
        return ""
    status = str((found or {}).get("status") or "")
    return status if status in ("completed", "failed", "cancelled") else ""


def _arrived_unseen(
    entry: dict[str, Any], jobs: list[str], states: dict[str, str], extras: list[str]
) -> bool:
    """Whether jobs this process has no record of fetched repositories that
    now verify, so the entry can deploy instead of reporting a restart.

    Only for jobs that fetch repositories on this machine (the recipe's
    ``downloads``): what the model's copy on a node says is not asked here.
    """
    if not extras or any(states.get(j) in ("failed", "cancelled") for j in jobs):
        return False
    lost = [j for j in jobs if j not in states and _lost(j)]
    if not lost:
        return False
    try:
        return all(_present(r) for r in [entry["model"], *extras])
    except Exception:  # noqa: BLE001 — a verdict that could not be had is "no"
        return False


def reconcile() -> int:
    """Settle every waiting record against what is on disk now.

    Returns how many were acted on. The deploys themselves are dispatched to
    their own threads — see :func:`_spawn_deploy` — so this returns promptly
    even when it found work.

    The hook above is the fast path and a restart never sees it, so this runs
    at startup: a model that arrived while the control plane was down still
    gets its deployment, and a schedule whose download died with the process is
    reported rather than left waiting for ever.
    """
    from spark_pulse import tools

    settled = 0
    for entry in listing(active_only=True):
        if entry["status"] == STATUS_DEPLOYING:
            # Interrupted between "model arrived" and "deployment created".
            # Reported rather than retried: the create may have got far enough
            # to start a container, and doing it twice is worse than saying so.
            _finish(
                entry["id"],
                STATUS_FAILED,
                error="the control plane restarted while this was deploying; "
                "check whether the deployment exists and re-issue it if not",
            )
            settled += 1
            continue
        jobs = jobs_of(entry)
        states = states_of(entry)
        # A job that finished while the hook was not listening is read from
        # the job table once and written to the entry.
        for job_id in jobs:
            if job_id not in states:
                seen = _terminal(job_id)
                if seen:
                    entry = record_job_state(entry["id"], job_id, seen) or entry
                    states = states_of(entry)
        extras = extras_of(entry)
        if len(jobs) > 1 or extras:
            # Decided by the jobs alone. With a job that fetches another
            # repository the model's presence below would be the wrong
            # question: the model can be here while that job still runs.
            if all(states.get(j) == "completed" for j in jobs):
                _spawn_deploy(entry)
                settled += 1
            elif _arrived_unseen(entry, jobs, states, extras):
                # A finished job that was cleared (Clear finished) before this
                # looked: its repositories verify, so it did finish.
                _spawn_deploy(entry)
                settled += 1
            elif any(states.get(j) in ("failed", "cancelled") for j in jobs) or any(
                j not in states and tools.models.get_download(j) is None for j in jobs
            ):
                lost = [j for j in jobs if j not in states and _lost(j)]
                _finish(
                    entry["id"],
                    STATUS_FAILED,
                    error=(
                        (
                            "the control plane restarted while a download this "
                            "was waiting on was running, and did not see it "
                            "finish; it may still be running on its node. Once "
                            "the files are on every node of the run, deploy again"
                        )
                        if lost
                        else "a download this was waiting on failed or was " "cancelled"
                    ),
                )
                settled += 1
            continue
        try:
            present = _present(entry["model"])
        except Exception:  # pragma: no cover - catalogue is best effort
            continue
        if present or (jobs and states.get(jobs[0]) == "completed"):
            _spawn_deploy(entry)
            settled += 1
            continue
        job = None
        if entry["download_job_id"]:
            try:
                job = tools.models.get_download(entry["download_job_id"])
            except Exception:  # pragma: no cover
                job = None
        if job is None:
            # The job table is this process's memory: a restart took it, and
            # with it any way to hear how the download ended. What is on disk
            # is not a complete copy (checked above), so say that rather than
            # that the download stopped, which nobody here knows.
            _finish(
                entry["id"],
                STATUS_FAILED,
                error=(
                    "the control plane restarted while this was waiting, and the "
                    f"download of {entry['model']} was not followed to its end; "
                    "what is on disk does not verify as a complete copy. If it is "
                    "still running, wait for it and deploy again"
                ),
            )
            settled += 1
        elif job.get("status") in ("failed", "cancelled"):
            _finish(
                entry["id"],
                STATUS_FAILED,
                error="the download this was waiting on is no longer running",
            )
            settled += 1
    return settled
