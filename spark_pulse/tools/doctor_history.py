"""The doctor's history: what was found and what was done, kept (#272).

A repair changes a machine, and the report that says what changed used to be
gone on the next page load. Every doctor call on a node now leaves rows here,
in a table of its own (``doctor_events``) that is append-only, separate from
the health sweep's latest-result row (``node_health``) and from the node's host
events (``node_events``); the node page merges them at read time when it wants
one timeline.

* **What is written.** A ``diagnose`` row for a read that found something not
  ok, or whose set of statuses differs from the last one kept (so a healthy
  dashboard polling the doctor does not fill the table, yet the first healthy
  read and the read that turns it back are both there). A ``treat`` row for
  every treat, and one ``repair`` row per :class:`Repair` with how it was
  carried out (``via``: ``helper``, ``ssh`` or ``human``) and whether it
  ``applied``. The sweep's ok-to-broken changes are ``transition`` rows, written
  through :func:`record_transition`.
* **Who.** ``principal`` is the signed-in operator when auth is on (empty when
  it is off) and ``trigger`` says how the call came: ``manual`` (the UI or the
  REST API), ``mcp`` or ``sweep``. This is a record of what happened to the
  node, not an audit of sessions.
* **No credentials.** A detail passes through the plan's redaction rule at any
  depth (a key that names a credential is replaced) and any literal the caller
  names (the sudo password of this call) is scrubbed out of every string
  before it is written.
* **Bounded on write**, like the event log: at most :data:`MAX_PER_NODE` rows
  per node, oldest first out, and nothing older than :data:`RETENTION_DAYS`;
  removing a node removes its history.
* **Never fails a doctor call.** Every write swallows and logs.

Real-only: a table and no node reached, the same code in both modes.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    Index,
    Integer,
    String,
    Text,
    delete,
    func,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse.db import Base, session_scope
from spark_pulse.tools.redaction import REDACTED, is_secret_env, redact_script

logger = logging.getLogger(__name__)

#: Rows kept per node. The oldest go first.
MAX_PER_NODE = 500

#: How long a row is kept, whatever the count.
RETENTION_DAYS = 90

#: At most this often per process the age sweep runs (see ``event_log``).
AGE_SWEEP_INTERVAL = 300.0

DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: A detail longer than this is cut: it is a record, not a log.
DETAIL_MAX = 4000

#: A literal shorter than this is not scrubbed out of strings.
MIN_SCRUB = 4

_sweep_lock = threading.Lock()
_last_sweep = 0.0


class DoctorEventRow(Base):
    """One thing the doctor found or did, as a row."""

    __tablename__ = "doctor_events"

    #: An insertion sequence rather than the time, so two rows of one call
    #: (a treat and its repairs) keep the order they were written in.
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    node_id: Mapped[str] = mapped_column(String(128), index=True)
    #: ISO-8601, what the page renders.
    ts: Mapped[str] = mapped_column(String(64), default="")
    #: The same instant as epoch seconds: what the sweep and ``before`` compare.
    recorded_at: Mapped[float] = mapped_column(Float, default=0.0, index=True)
    #: ``diagnose`` | ``treat`` | ``repair`` | ``transition``
    kind: Mapped[str] = mapped_column(String(16), default="diagnose")
    #: ``manual`` | ``mcp`` | ``sweep``
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    #: Who ran it: the signed-in principal, empty with sign-in off.
    principal: Mapped[str] = mapped_column(String(255), default="")
    check: Mapped[str] = mapped_column(String(128), default="")
    status_from: Mapped[str] = mapped_column(String(16), default="")
    status_to: Mapped[str] = mapped_column(String(16), default="")
    #: ``helper`` | ``ssh`` | ``human`` for a repair.
    via: Mapped[str] = mapped_column(String(16), default="")
    action: Mapped[str] = mapped_column(Text, default="")
    applied: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    #: A compact report for ``diagnose`` and ``treat`` rows; null otherwise.
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_doctor_events_node_recorded", "node_id", "recorded_at"),
    )


# ── What may be written ──────────────────────────────────────────────────────


def clean(value: Any, scrub: Iterable[str] = ()) -> Any:
    """``value`` safe to store: credentials out, at any depth.

    A mapping key that names a credential has its value replaced with the
    plan's placeholder, and every non-empty string in ``scrub`` (the sudo
    password of this call) is removed from every string, wherever it sits.
    """
    # A password of one to three characters would blank every occurrence of
    # those letters; the structural redaction still applies.
    needles = [s for s in scrub if s and len(s) >= MIN_SCRUB]

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                str(k): (REDACTED if is_secret_env(str(k)) else walk(v))
                for k, v in item.items()
            }
        if isinstance(item, (list, tuple, set)):
            return [walk(v) for v in item]
        if isinstance(item, str):
            item = redact_script(item)
            for needle in needles:
                item = item.replace(needle, REDACTED)
            return item
        if item is None or isinstance(item, (bool, int, float)):
            return item
        return walk(str(item))

    return walk(value)


def _text(value: Any, scrub: Iterable[str]) -> str:
    return str(clean(str(value or ""), scrub))[:DETAIL_MAX]


def statuses_of(report: dict[str, Any]) -> dict[str, str]:
    """The ``check -> status`` map of a report: what "the set changed" compares."""
    return {
        str(f.get("check")): str(f.get("status"))
        for f in report.get("findings") or []
        if isinstance(f, dict)
    }


def worst(statuses: Iterable[str]) -> str:
    """The worst of some check statuses, as one word."""
    held = set(statuses)
    for level in ("broken", "warn", "unknown"):
        if level in held:
            return level
    return "ok"


def compact(report: dict[str, Any], scrub: Iterable[str] = ()) -> dict[str, Any]:
    """A report cut to what a history needs: no capabilities, no plans."""
    findings = [
        {
            "check": f.get("check"),
            "status": f.get("status"),
            "detail": f.get("detail"),
            "verdict": f.get("verdict"),
        }
        for f in report.get("findings") or []
        if isinstance(f, dict)
    ]
    repairs = [
        {k: r.get(k) for k in ("check", "action", "applied", "detail", "via")}
        for r in report.get("repairs") or []
        if isinstance(r, dict)
    ]
    return clean(
        {
            "healthy": bool(report.get("healthy")),
            "channels": list(report.get("channels") or []),
            "findings": findings,
            "repairs": repairs,
        },
        scrub,
    )


# ── Writing ──────────────────────────────────────────────────────────────────


#: One lock per node, held across "is this read new?" and the write that
#: records it, so two readers that saw the same last statuses cannot both
#: write, and a slow node never holds another's. It is per process: with
#: several replicas two can still both write one row, which only costs a
#: repeated row, never a lost one.
_DIAGNOSE_LOCKS: dict[str, threading.Lock] = {}
_DIAGNOSE_LOCKS_GUARD = threading.Lock()


def _diagnose_lock(node_id: str) -> threading.Lock:
    with _DIAGNOSE_LOCKS_GUARD:
        return _DIAGNOSE_LOCKS.setdefault(node_id, threading.Lock())


def _write(
    node_id: str, rows: list[dict[str, Any]], now: float | None = None
) -> list[str]:
    """Add ``rows`` for a node and apply retention.

    Returns the ``event_id`` of each row written, in order; empty if it failed.
    """
    if not node_id or not rows:
        return []
    moment = time.time() if now is None else now
    stamp = datetime.fromtimestamp(moment, timezone.utc).isoformat()
    keys = [uuid.uuid4().hex for _ in rows]
    try:
        with session_scope() as db:
            for key, fields in zip(keys, rows):
                db.add(
                    DoctorEventRow(
                        event_id=key,
                        node_id=node_id,
                        recorded_at=moment,
                        ts=stamp,
                        **fields,
                    )
                )
    except Exception as exc:  # noqa: BLE001 — a history must not fail a doctor call
        logger.warning("could not record the doctor's history for %s: %s", node_id, exc)
        return []
    try:
        trim(node_id)
        sweep_if_due(moment)
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive
        logger.debug("could not apply doctor history retention: %s", exc)
    return keys


def last_statuses(node_id: str) -> dict[str, str] | None:
    """The status map of the newest kept ``diagnose`` row, if any."""
    with session_scope() as db:
        report = db.execute(
            select(DoctorEventRow.report)
            .where(
                DoctorEventRow.node_id == node_id,
                DoctorEventRow.kind == "diagnose",
            )
            .order_by(DoctorEventRow.seq.desc())
            .limit(1)
        ).scalar_one_or_none()
    if not isinstance(report, dict):
        return None
    return statuses_of(report)


def record_diagnose(
    node_id: str,
    report: dict[str, Any],
    *,
    trigger: str = "manual",
    principal: str = "",
    scrub: Iterable[str] = (),
    still_current: Callable[[], bool] | None = None,
) -> str | None:
    """Keep a read, but only one that says something new.

    Written when the status set differs from the last ``diagnose`` row kept
    (including the first read). A read that repeats the last one, healthy or
    not, writes nothing, so a dashboard polling the doctor leaves no trace.
    Returns the written row's ``event_id`` (what :func:`forget_event` takes),
    or ``None`` when nothing was written.

    ``still_current`` is asked after the write with the node's lock still
    held; false (the node was removed meanwhile) deletes the row before the
    lock is released, so a node enrolled again under the id never compares
    its first read with a row about to vanish.
    """
    try:
        current = statuses_of(report)
        bad = sorted(c for c, s in current.items() if s != "ok")
        # The same answer as the last read kept says nothing new, whether it is
        # all ok or the same fault again: a page left open must not push the
        # treats and repairs out of the cap.
        detail = f"{len(bad)} not ok: {', '.join(bad)}" if bad else "every check is ok"
        row = {
            "kind": "diagnose",
            "trigger": trigger,
            "principal": principal[:255],
            "status_to": worst(current.values()),
            "detail": detail,
            "report": compact(report, scrub),
        }
        with _diagnose_lock(node_id):
            if last_statuses(node_id) == current:
                return None
            keys = _write(node_id, [row])
            if keys and still_current is not None and not still_current():
                forget_event(keys[0])
                return None
            return keys[0] if keys else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not record a doctor read of %s: %s", node_id, exc)
        return None


def record_treat(
    node_id: str,
    report: dict[str, Any],
    *,
    trigger: str = "manual",
    principal: str = "",
    scrub: Iterable[str] = (),
) -> bool:
    """Keep a treat: one ``treat`` row, then one ``repair`` row per repair."""
    try:
        repairs = [r for r in report.get("repairs") or [] if isinstance(r, dict)]
        done = sum(1 for r in repairs if r.get("applied"))
        rows: list[dict[str, Any]] = [
            {
                "kind": "treat",
                "trigger": trigger,
                "principal": principal[:255],
                "status_to": worst(statuses_of(report).values()),
                "detail": f"{done} of {len(repairs)} repairs applied",
                "report": compact(report, scrub),
            }
        ]
        for r in repairs:
            rows.append(
                {
                    "kind": "repair",
                    "trigger": trigger,
                    "principal": principal[:255],
                    "check": str(r.get("check") or "")[:128],
                    "via": str(r.get("via") or "")[:16],
                    "action": _text(r.get("action"), scrub),
                    "applied": bool(r.get("applied")),
                    "detail": _text(r.get("detail"), scrub),
                }
            )
        return bool(_write(node_id, rows))
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not record a doctor treat of %s: %s", node_id, exc)
        return False


def record_treat_failure(
    node_id: str,
    error: str,
    *,
    trigger: str = "manual",
    principal: str = "",
    scrub: Iterable[str] = (),
    touched: bool = True,
) -> bool:
    """Keep a treat that raised. It may have changed the node before it did,
    unless ``touched`` is false: it failed before any repair step started (only
    reads had run), and the row says nothing was changed."""
    try:
        text = (
            f"the treat failed, and the node may have been changed: {error}"
            if touched
            else f"the treat failed before any repair began, nothing was changed: {error}"
        )
        return bool(
            _write(
                node_id,
                [
                    {
                        "kind": "treat",
                        "trigger": trigger,
                        "principal": principal[:255],
                        "status_to": "unknown",
                        "applied": False,
                        "detail": _text(text, scrub),
                    }
                ],
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not record a failed treat of %s: %s", node_id, exc)
        return False


#: A check going to or from this is a missed answer, not a change.
UNKNOWN = "unknown"


def record_changes(
    node_id: str, before: list[dict[str, Any]], after: list[dict[str, Any]]
) -> int:
    """One ``transition`` row for each check whose status differs. Never raises."""
    try:
        was = {str(f.get("check")): f for f in before}
        written = 0
        for f in after:
            old = was.get(str(f.get("check")))
            was_s, now_s = old.get("status") if old else None, f.get("status")
            if old is not None and was_s != now_s and UNKNOWN not in (was_s, now_s):
                written += record_transition(
                    node_id,
                    str(f.get("check")),
                    str(old.get("status")),
                    str(f.get("status")),
                    str(f.get("detail") or ""),
                )
        return written
    except Exception:  # noqa: BLE001
        logger.debug("could not record changes of %s", node_id, exc_info=True)
        return 0


def record_transition(
    node_id: str,
    check: str,
    status_from: str,
    status_to: str,
    detail: str = "",
    *,
    trigger: str = "sweep",
) -> bool:
    """Keep a check changing status (the sweep's ok to broken, and back)."""
    try:
        return bool(
            _write(
                node_id,
                [
                    {
                        "kind": "transition",
                        "trigger": trigger,
                        "check": check[:128],
                        "status_from": status_from[:16],
                        "status_to": status_to[:16],
                        "detail": _text(detail, ()),
                    }
                ],
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not record a transition of %s: %s", node_id, exc)
        return False


# ── Retention ────────────────────────────────────────────────────────────────


def trim(node_id: str) -> int:
    """Drop this node's oldest rows beyond :data:`MAX_PER_NODE`."""
    with session_scope() as db:
        held = (
            db.execute(
                select(func.count())
                .select_from(DoctorEventRow)
                .where(DoctorEventRow.node_id == node_id)
            ).scalar()
            or 0
        )
        excess = held - MAX_PER_NODE
        if excess <= 0:
            return 0
        # By rank, oldest first within each: reads, then transitions, then
        # treats and repairs, which are what the history is for. The newest
        # read is never dropped: it is what the next read is compared with.
        newest_read = db.execute(
            select(func.max(DoctorEventRow.seq)).where(
                DoctorEventRow.node_id == node_id, DoctorEventRow.kind == "diagnose"
            )
        ).scalar()
        doomed: list[int] = []
        for kinds in (("diagnose",), ("transition",), ("treat", "repair")):
            need = excess - len(doomed)
            if need <= 0:
                break
            query = (
                select(DoctorEventRow.seq)
                .where(
                    DoctorEventRow.node_id == node_id,
                    DoctorEventRow.kind.in_(kinds),
                )
                .order_by(DoctorEventRow.seq.asc())
                .limit(need)
            )
            if newest_read is not None and kinds == ("diagnose",):
                query = query.where(DoctorEventRow.seq != newest_read)
            doomed += list(db.execute(query).scalars().all())
        if not doomed:
            return 0
        db.execute(delete(DoctorEventRow).where(DoctorEventRow.seq.in_(doomed)))
        return len(doomed)


def sweep(now: float | None = None) -> int:
    """Drop every row older than :data:`RETENTION_DAYS`. Returns how many."""
    cutoff = (time.time() if now is None else now) - RETENTION_DAYS * 86400
    with session_scope() as db:
        result = db.execute(
            delete(DoctorEventRow).where(DoctorEventRow.recorded_at < cutoff)
        )
        return int(result.rowcount or 0)


def sweep_if_due(now: float | None = None) -> int:
    """The age sweep, at most once every :data:`AGE_SWEEP_INTERVAL` seconds."""
    global _last_sweep
    moment = time.time() if now is None else now
    with _sweep_lock:
        if _last_sweep and moment - _last_sweep < AGE_SWEEP_INTERVAL:
            return 0
        _last_sweep = moment
    return sweep(moment)


# ── Reading ──────────────────────────────────────────────────────────────────


def frame_of(row: DoctorEventRow) -> dict[str, Any]:
    return {
        "seq": row.seq,
        "event_id": row.event_id,
        "node_id": row.node_id,
        "timestamp": row.ts,
        "kind": row.kind,
        "trigger": row.trigger,
        "principal": row.principal,
        "check": row.check,
        "status_from": row.status_from,
        "status_to": row.status_to,
        "via": row.via,
        "action": row.action,
        "applied": row.applied,
        "detail": row.detail,
        "report": row.report,
    }


def history(
    node_id: str, limit: int = DEFAULT_LIMIT, before_seq: int | None = None
) -> dict[str, Any]:
    """A node's doctor history, newest first, with how many rows are held.

    Paged on ``seq`` (the insertion order): only rows with a smaller ``seq``
    than ``before_seq`` come back. Rows of one call share a timestamp, so a
    time cursor would split a treat from its repairs or skip them.
    """
    capped = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    with session_scope() as db:
        total = (
            db.execute(
                select(func.count())
                .select_from(DoctorEventRow)
                .where(DoctorEventRow.node_id == node_id)
            ).scalar()
            or 0
        )
        query = select(DoctorEventRow).where(DoctorEventRow.node_id == node_id)
        if before_seq is not None:
            query = query.where(DoctorEventRow.seq < before_seq)
        rows = (
            db.execute(query.order_by(DoctorEventRow.seq.desc()).limit(capped))
            .scalars()
            .all()
        )
        return {
            "node_id": node_id,
            "events": [frame_of(r) for r in rows],
            "total": int(total),
            "limit": capped,
            "next_before_seq": rows[-1].seq if len(rows) == capped and rows else None,
            "max_per_node": MAX_PER_NODE,
            "retention_days": RETENTION_DAYS,
        }


def forget(node_id: str) -> int:
    """Drop a removed node's history. Never raises."""
    try:
        with session_scope() as db:
            result = db.execute(
                delete(DoctorEventRow).where(DoctorEventRow.node_id == node_id)
            )
            return int(result.rowcount or 0)
    except Exception:  # noqa: BLE001
        logger.debug(
            "could not forget the doctor history of %s", node_id, exc_info=True
        )
        return 0


def forget_event(event_id: str) -> int:
    """Drop one row by its ``event_id``. Never raises.

    What a write that went stale removes: its own row, never the rows a node
    enrolled again under the same id has written since.
    """
    if not event_id:
        return 0
    try:
        with session_scope() as db:
            result = db.execute(
                delete(DoctorEventRow).where(DoctorEventRow.event_id == event_id)
            )
            return int(result.rowcount or 0)
    except Exception:  # noqa: BLE001
        logger.debug("could not forget doctor event %s", event_id, exc_info=True)
        return 0


def publish(node_id: str, message: str) -> None:
    """A ``node_health`` frame so an open node page refreshes. Never raises."""
    try:
        import asyncio

        from spark_pulse.sse import _get_event_broadcaster
        from spark_pulse.tools.backends.docker import state
        from spark_pulse.tools.events import DeploymentEvent, EventType

        event = DeploymentEvent(
            event_type=EventType.NODE_HEALTH,
            resource=node_id,
            resource_type="node",
            message=message,
            metadata={"source": "doctor"},
        )
        loop = state._loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(_get_event_broadcaster().emit(event), loop)
    except Exception:  # noqa: BLE001
        logger.debug(
            "could not publish the doctor frame for %s", node_id, exc_info=True
        )
