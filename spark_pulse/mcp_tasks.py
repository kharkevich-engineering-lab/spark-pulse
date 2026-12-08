"""Long operations over MCP: following them, and the Tasks extension.

Most of what takes time here does not take time *in the call*:
``create_deployment`` answers ``starting`` at once and the run converges in
the background; ``download_model`` and ``pull_image`` answer with a queued job.
A client that only gets the call's answer has to poll for the outcome itself.
So a starting call carries a **follow** — which status tool reads the
operation, what id to pass it, which states are the end — and two things use
it:

* a call that asked for **progress** (a ``progressToken`` and a stream) is
  followed to its end within the tool's time budget, each reading a progress
  notification (``mcp_http``);
* a call from a client that declared the **Tasks extension**
  (``io.modelcontextprotocol/tasks``) is answered with a task handle at once,
  and the task follows the operation to its end with no time budget at all.

Either way the result is ``{"response": <the call's answer>, "outcome": <the
last reading>}``, flagged as an error when the operation ended in failure — a
tool execution error, never a JSON-RPC one, which is the only thing a task's
``failed`` status may carry.

Tasks live in the database (``mcp_tasks``, #286), so a request answered by a
different process than the one that started the task still finds it. What
stays in memory is only what cannot be stored: the asyncio worker that follows
the operation and the queues of the listen streams watching it, both on the
process serving them. A task records the lease term it was started under, and
the leader that takes a higher term marks every task still ``working`` under a
lower one ``failed: control plane restarted`` (:func:`fail_stale`): unknown is
not done. Every task is bound to the subject that created it: another caller
asking for its id is told it does not exist.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import JSON, BigInteger, Float, String, Text, delete, select, update
from sqlalchemy.exc import DataError, DBAPIError, StatementError
from sqlalchemy.orm import Mapped, mapped_column
from starlette.concurrency import run_in_threadpool

from spark_pulse.db import Base, session_scope

logger = logging.getLogger(__name__)

EXTENSION = "io.modelcontextprotocol/tasks"
#: How long a finished task can still be read.
TTL_MS = 3_600_000
POLL_INTERVAL_MS = 2_000
#: Between two readings of a followed operation.
FOLLOW_SECONDS = 2.0
#: How long a task follows at most, deadline or not.
FOLLOW_LIMIT_SECONDS = 24 * 3600.0
#: Readings in a row that may fail before the operation counts as unreadable.
MAX_FAILED_READS = 30

TERMINAL = ("completed", "failed", "cancelled")


# ── Following an operation ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Follow:
    """How to read a started operation until it ends."""

    tool: str  # the status tool
    arg: str  # its id argument
    id_field: str  # where the start response says the id
    state_field: str
    done: tuple[str, ...]
    #: End states that mean the operation failed.
    failed: tuple[str, ...]
    describe: Callable[[dict[str, Any]], str]

    def id_of(self, response: Any) -> str | None:
        if isinstance(response, dict) and response.get(self.id_field):
            return str(response[self.id_field])
        return None

    def state_of(self, reading: Any) -> str:
        if isinstance(reading, dict):
            return str(reading.get(self.state_field) or "")
        return ""


def _fraction(done: Any, total: Any) -> str:
    try:
        if total and float(total) > 0:
            return f" {float(done or 0) / float(total):.0%}"
    except (TypeError, ValueError):
        pass
    return ""


def _run_text(reading: dict[str, Any]) -> str:
    phase = reading.get("phase") or reading.get("status") or "unknown"
    reason = reading.get("phase_reason") or reading.get("error_message")
    return f"run {phase}" + (f": {reason}" if reason else "")


def _download_text(reading: dict[str, Any]) -> str:
    text = f"download {reading.get('status', '')}" + _fraction(
        reading.get("bytes_done"), reading.get("bytes_total")
    )
    if reading.get("current_file"):
        text += f" ({reading['current_file']})"
    return text + (f": {reading['error']}" if reading.get("error") else "")


def _pull_text(reading: dict[str, Any]) -> str:
    text = f"pull {reading.get('status', '')}"
    if reading.get("percent"):
        text += f" {float(reading['percent']):.0f}%"
    return text + (f": {reading['error']}" if reading.get("error") else "")


def _benchmark_text(reading: dict[str, Any]) -> str:
    return f"benchmark {reading.get('status', '')}"


_JOB_END = ("completed", "failed", "cancelled")

FOLLOWS: dict[str, Follow] = {
    "create_deployment": Follow(
        "get_deployment",
        "id",
        "id",
        "phase",
        done=("running", "error", "stopped"),
        failed=("error", "stopped"),
        describe=_run_text,
    ),
    "download_model": Follow(
        "model_download_status",
        "job_id",
        "id",
        "status",
        done=_JOB_END,
        failed=("failed", "cancelled"),
        describe=_download_text,
    ),
    "pull_image": Follow(
        "image_pull_status",
        "job_id",
        "id",
        "status",
        done=_JOB_END,
        failed=("failed", "cancelled"),
        describe=_pull_text,
    ),
    "run_benchmark": Follow(
        "get_benchmark",
        "id",
        "benchmark_id",
        "status",
        done=("completed", "error"),
        failed=("error",),
        describe=_benchmark_text,
    ),
}

#: A tool whose call alone can outlast a connection. Tasks wrap these too.
LONG_CALL_SECONDS = 60.0

Read = Callable[[str, dict[str, Any]], Awaitable[tuple[int, Any]]]
Report = Callable[[str], Awaitable[None]]


async def follow(
    spec: Follow,
    response: Any,
    *,
    read: Read,
    report: Report,
    deadline: float | None = None,
) -> tuple[Any, bool, bool]:
    """Read the operation ``response`` started until it ends.

    Returns ``(last_reading, ended, failed)``. ``ended`` is False when the
    deadline came first or the operation could not be read: gone (404), or
    ``MAX_FAILED_READS`` failures in a row, or ``FOLLOW_LIMIT_SECONDS`` spent —
    so a run deleted while it was queued does not leave a task working
    forever.
    """
    op_id = spec.id_of(response)
    if op_id is None:
        return None, False, False
    reading: Any = response
    last_text = ""
    failures = 0
    limit = time.monotonic() + FOLLOW_LIMIT_SECONDS
    deadline = limit if deadline is None else min(deadline, limit)
    while True:
        status, data = await read(spec.tool, {spec.arg: op_id})
        if status == 404:
            return reading, False, False
        if status >= 400 or not isinstance(data, dict):
            failures += 1
            if failures >= MAX_FAILED_READS:
                return reading, False, False
        else:
            failures = 0
        if status < 400 and isinstance(data, dict):
            reading = data
            text = spec.describe(data)
            if text != last_text:
                last_text = text
                await report(text)
            state = spec.state_of(data)
            if state in spec.done:
                return reading, True, state in spec.failed
        if time.monotonic() >= deadline:
            return reading, False, False
        await asyncio.sleep(FOLLOW_SECONDS)


def followed_result(response: Any, outcome: Any) -> dict[str, Any]:
    return {"response": response, "outcome": outcome}


# ── The task store ───────────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class McpTask(Base):
    """One MCP task: what ``tasks/get`` answers, and the term that owns it."""

    __tablename__ = "mcp_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(16), default="working")
    status_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[str] = mapped_column(String(40))
    last_updated_at: Mapped[str] = mapped_column(String(40))
    finished: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: The lease term of the process that runs the task.
    term: Mapped[int] = mapped_column(BigInteger, default=0)


@dataclass
class TaskRecord:
    task_id: str
    subject: str
    status: str = "working"
    status_message: str = ""
    created_at: str = field(default_factory=_now_iso)
    last_updated_at: str = field(default_factory=_now_iso)
    finished: float | None = None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    term: int = 0

    @property
    def worker(self) -> asyncio.Task | None:
        """The follower on *this* process; None for a task another one runs."""
        return _workers.get(self.task_id)

    def wire(self) -> dict[str, Any]:
        """The task as ``tasks/get`` and ``notifications/tasks`` carry it."""
        body: dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.last_updated_at,
            "ttlMs": TTL_MS,
            "pollIntervalMs": POLL_INTERVAL_MS,
        }
        if self.status_message:
            body["statusMessage"] = self.status_message
        if self.status == "completed" and self.result is not None:
            body["result"] = self.result
        if self.status == "failed" and self.error is not None:
            body["error"] = self.error
        return body


_COLUMNS = (
    "subject",
    "status",
    "status_message",
    "created_at",
    "last_updated_at",
    "finished",
    "result",
    "error",
    "term",
)

#: task id -> the asyncio task following it, on this process only.
_workers: dict[str, asyncio.Task] = {}
#: task id -> queues of the listen streams watching it.
_watchers: dict[str, set[asyncio.Queue]] = {}


def _term() -> int:
    from spark_pulse.tools import leadership

    lease = leadership.current()
    return lease.term if lease is not None else 0


def _row_record(row: McpTask) -> TaskRecord:
    return TaskRecord(
        task_id=row.task_id,
        subject=row.subject,
        status=row.status,
        status_message=row.status_message or "",
        created_at=row.created_at,
        last_updated_at=row.last_updated_at,
        finished=row.finished,
        result=row.result,
        error=row.error,
        term=int(row.term or 0),
    )


#: Between two sweeps of finished tasks past their time to live. A read never
#: waits on one: it filters the expired out itself.
SWEEP_SECONDS = 60.0
_last_sweep = 0.0


def _sweep(now: float | None = None, *, force: bool = False) -> None:
    """Drop finished tasks past their time to live, at most once a minute."""
    global _last_sweep
    now = time.time() if now is None else now
    if not force and now - _last_sweep < SWEEP_SECONDS:
        return
    _last_sweep = now
    with session_scope() as db:
        ids = list(
            db.execute(
                select(McpTask.task_id).where(McpTask.finished < now - TTL_MS / 1000)
            ).scalars()
        )
        if ids:
            db.execute(delete(McpTask).where(McpTask.task_id.in_(ids)))
    for task_id in ids:
        _watchers.pop(task_id, None)


def _values(record: TaskRecord, *skip: str) -> dict[str, Any]:
    return {k: getattr(record, k) for k in _COLUMNS if k not in skip}


def _insert(record: TaskRecord) -> None:
    with session_scope() as db:
        db.add(McpTask(task_id=record.task_id, **_values(record)))


def _save(record: TaskRecord) -> bool:
    """Write ``record`` unless the stored task already ended.

    A deposed leader's follower finishing late must not overwrite the
    ``failed`` a new leader wrote for it, nor a cancel its own ending.
    """
    with session_scope() as db:
        done = db.execute(
            update(McpTask)
            .where(
                McpTask.task_id == record.task_id,
                McpTask.status.notin_(TERMINAL),
            )
            .values(**_values(record, "term"))
        )
        return bool(done.rowcount)


def load(task_id: Any, subject: str) -> TaskRecord | None:
    """The task, if it exists and belongs to ``subject``. Blocks on the
    database: call it from a thread, or use :func:`get`."""
    if not isinstance(task_id, str):
        return None
    with session_scope() as db:
        row = db.get(McpTask, task_id)
        record = None if row is None else _row_record(row)
    if record is None or not secrets.compare_digest(record.subject, subject):
        return None
    if record.finished is not None and time.time() - record.finished > TTL_MS / 1000:
        return None
    return record


async def get(task_id: Any, subject: str) -> TaskRecord | None:
    return await run_in_threadpool(load, task_id, subject)


def _adopt(record: TaskRecord) -> None:
    """Take the stored row's state: another process ended the task first."""
    with session_scope() as db:
        row = db.get(McpTask, record.task_id)
        stored = None if row is None else _row_record(row)
    if stored is not None:
        for name in _COLUMNS:
            setattr(record, name, getattr(stored, name))


def watch(task_id: str) -> asyncio.Queue:
    queue: asyncio.Queue = asyncio.Queue()
    _watchers.setdefault(task_id, set()).add(queue)
    return queue


def unwatch(task_id: str, queue: asyncio.Queue) -> None:
    watchers = _watchers.get(task_id)
    if watchers is not None:
        watchers.discard(queue)
        if not watchers:
            _watchers.pop(task_id, None)


def _touch(record: TaskRecord) -> None:
    record.last_updated_at = _now_iso()
    if record.status in TERMINAL and record.finished is None:
        record.finished = time.time()


def _notify(record: TaskRecord) -> None:
    for queue in list(_watchers.get(record.task_id, ())):
        queue.put_nowait(record.wire())


def _persist(record: TaskRecord) -> None:
    """Write the change; when the stored task had already ended (a new leader
    failed it, a cancel won) the stored state is the truth, and what watchers
    hear."""
    _touch(record)
    if not _save(record):
        _adopt(record)


def _changed(record: TaskRecord) -> None:
    _persist(record)
    _notify(record)


async def _changed_async(record: TaskRecord) -> None:
    await run_in_threadpool(_persist, record)
    _notify(record)


#: Tries to write a task's last state, and the pause between them.
FINAL_ATTEMPTS = 4
FINAL_RETRY_SECONDS = 0.5


def _is_data_error(exc: BaseException) -> bool:
    """Whether the database refused the *value*, so a retry cannot help.

    A result that will not serialise or a column that will not hold it. A
    connection that dropped (``OperationalError``) says nothing about the
    result, which is kept intact for the retry.
    """
    if isinstance(exc, (TypeError, ValueError, DataError)):
        return True
    if isinstance(exc, DBAPIError):
        return False
    # SQLAlchemy wraps a bind-time failure (JSON serialising) in StatementError.
    return isinstance(exc, StatementError) and isinstance(
        exc.orig, (TypeError, ValueError)
    )


async def _write_final(record: TaskRecord) -> None:
    """Make sure the task's terminal state reaches the database, and is heard.

    A failed write must not leave a task ``working`` for ever: retry briefly
    with the result intact, and if the *value* is what the database refuses
    record the task as failed with that reason instead. Whatever happens,
    watchers are told the state this process holds before it returns.
    """
    written = False
    try:
        for attempt in range(FINAL_ATTEMPTS):
            try:
                await _changed_async(record)
                written = True
                return
            except Exception as exc:
                logger.exception(
                    "could not record MCP task %s as %s (try %d)",
                    record.task_id,
                    record.status,
                    attempt + 1,
                )
                if _is_data_error(exc) and record.status == "completed":
                    record.status = "failed"
                    record.result = None
                    record.error = {
                        "code": -32603,
                        "message": "Internal error: the result could not be recorded",
                    }
                else:
                    await asyncio.sleep(FINAL_RETRY_SECONDS)
        logger.error(
            "MCP task %s was left unrecorded; the next leader will fail it",
            record.task_id,
        )
    finally:
        if not written:
            _touch(record)
            _notify(record)


async def start(
    subject: str,
    work: Callable[[Report], Awaitable[dict[str, Any]]],
    *,
    message: str,
) -> TaskRecord:
    """Create a task that runs ``work`` and records what it returns.

    ``work`` returns the tool result; a raised exception is the task's
    JSON-RPC error. The record is stored before this returns, so a
    ``tasks/get`` for its id resolves the moment the handle is sent.
    """
    record = TaskRecord(
        task_id=secrets.token_urlsafe(24), subject=subject, term=_term()
    )
    record.status_message = message

    def store() -> None:
        _sweep()
        _insert(record)

    await run_in_threadpool(store)

    async def report(text: str) -> None:
        if record.status == "working" and text != record.status_message:
            record.status_message = text
            try:
                await _changed_async(record)
            except Exception:  # a progress note is not worth the task
                logger.exception(
                    "could not record MCP task %s progress", record.task_id
                )

    async def run() -> None:
        try:
            try:
                result = await work(report)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # recorded, not raised: nobody awaits this
                logger.exception("MCP task %s failed", record.task_id)
                if record.status == "working":
                    record.status = "failed"
                    record.error = {
                        "code": -32603,
                        "message": f"Internal error: {exc}",
                    }
                    await _write_final(record)
                return
            if record.status == "working":
                record.status = "completed"
                record.result = result
                record.status_message = ""
                await _write_final(record)
        finally:
            _workers.pop(record.task_id, None)

    _workers[record.task_id] = asyncio.ensure_future(run())
    return record


async def cancel(record: TaskRecord) -> None:
    """Stop following. The operation itself is not undone: a run keeps
    converging and a download keeps going until stopped with its own tool."""
    if record.status in TERMINAL:
        return
    record.status = "cancelled"
    record.status_message = (
        "Stopped following. The operation itself was not undone; stop it with "
        "its own tool if it should not finish."
    )
    worker = _workers.get(record.task_id)
    if worker is not None:
        worker.cancel()
    await _changed_async(record)


RESTARTED = "control plane restarted"


def fail_stale(term: int) -> int:
    """Mark every task a lower term left ``working`` as failed.

    Run by the process that has just taken the lease at ``term``: the process
    that was following those tasks is gone (or deposed), so they will never
    finish, and a client polling one is owed a definite answer rather than
    ``working`` for ever. A task whose follower is alive on *this* process
    (the same replica regaining the lease) is not ended: it is re-stamped with
    the new term and runs on. Returns how many it ended.
    """
    now = time.time()
    mine = [task_id for task_id, worker in _workers.items() if not worker.done()]
    with session_scope() as db:
        if mine:
            db.execute(
                update(McpTask)
                .where(
                    McpTask.task_id.in_(mine),
                    McpTask.status == "working",
                    McpTask.term < term,
                )
                .values(term=term)
            )
        done = db.execute(
            update(McpTask)
            .where(
                McpTask.status == "working",
                McpTask.term < term,
                McpTask.task_id.notin_(mine),
            )
            .values(
                status="failed",
                status_message="",
                error={"code": -32603, "message": f"Internal error: {RESTARTED}"},
                finished=now,
                last_updated_at=_now_iso(),
            )
        )
        return int(done.rowcount or 0)


def clear() -> None:
    """Every task, for tests."""
    for worker in list(_workers.values()):
        worker.cancel()
    _workers.clear()
    _watchers.clear()
    with session_scope() as db:
        db.execute(delete(McpTask))


__all__ = [
    "EXTENSION",
    "FOLLOWS",
    "Follow",
    "McpTask",
    "TaskRecord",
    "cancel",
    "fail_stale",
    "follow",
    "followed_result",
    "get",
    "load",
    "start",
    "unwatch",
    "watch",
]
