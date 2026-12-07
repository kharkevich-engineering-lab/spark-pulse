"""The deployment record store.

Every deployment — running, stopped or half-finished — is a row in one JSON
file. :mod:`spark_pulse.tools.native_runtime` owns what those rows *mean*; this
module owns the file: where it lives, that it is written atomically, and that an
unreadable one is an error rather than an empty world.

Real-only on purpose, like ``atomic_json`` and ``labels``: there is no
behaviour here to simulate, only a file. Simulation mode changes *where* the
file is (the gitignored ``spark_pulse/data/`` copy, so an e2e run never touches
an operator's real state) and nothing else, so both modes run this code.

A record never carries a PID: a process is meaningless without the machine it
is on, and every process this system ends goes through the agent on the node
that holds it.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Any

from sqlalchemy import JSON, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, object_session

from spark_pulse.config import config
from spark_pulse.db import Base, engine, is_done, mark_done_within, session_scope
from spark_pulse.tools import event_log
from spark_pulse.tools.atomic_json import (
    StateFileError as StateFileError,
    read_state_file,
)

logger = logging.getLogger(__name__)

#: Where the records live. Simulation writes to the gitignored package copy so
#: an e2e run cannot overwrite the deployments of the machine it runs on.
RECORDS_FILE = (
    Path(__file__).resolve().parent.parent / "data" / "deployments.json"
    if os.environ.get("SIMULATION_MODE", "0") == "1"
    else Path.home() / ".config" / "spark-pulse" / "deployments.json"
)

# Matches -e KEY=VALUE and redacts the value. A record written by an older
# build stored the whole forked command line, tokens included; sanitising on
# read is what gets those out of a file somebody already has.
_SENSITIVE_ENV_RE = re.compile(r"(-e\s+\w+=)\S+")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _redact(cmd: str) -> str:
    return _SENSITIVE_ENV_RE.sub(r"\1[REDACTED]", cmd)


# ── The table ────────────────────────────────────────────────────────────────


class DeploymentRow(Base):
    """One deployment, as a row.

    The identifying and queryable fields are columns; the rest of the record
    is a JSON document. That split is deliberate rather than lazy: the record
    shape belongs to :mod:`spark_pulse.tools.native_runtime` and is still
    moving — ranks, orphans, warnings, engine details — while ``id``,
    ``status`` and ``runtime`` are what everything else filters on and what a
    future index would be built over. Normalising a shape that is still
    changing would make every change to it a migration.
    """

    __tablename__ = "deployments"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), default="", index=True)
    runtime: Mapped[str] = mapped_column(String(32), default="", index=True)
    created_at: Mapped[str] = mapped_column(String(64), default="")
    record: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


def _fields_of(record: dict[str, Any]) -> dict[str, Any]:
    """The columns a record projects onto, denormalised out of the document."""
    return {
        "id": str(record.get("id") or ""),
        "status": str(record.get("status") or ""),
        "runtime": str(record.get("runtime") or ""),
        "created_at": str(record.get("created_at") or ""),
        "record": record,
    }


def _fence(db: Any) -> None:
    """Hold a write to the lease (#315): in the writer's own transaction, the
    lease row must still name this process and term. A no-op unless this
    process holds a lease in HA mode, so single-replica writes are unchanged."""
    from spark_pulse.tools import leadership

    leadership.fence(db)


def _row_of(record: dict[str, Any], db: Any, fenced: bool = True) -> DeploymentRow:
    if fenced:
        _fence(db)
    _guard_transition(None, record)
    return DeploymentRow(**_fields_of(record))


#: Set (the test suite sets it) to refuse a write whose phase change the
#: transition table does not allow. Unset, the write goes through and the
#: refusal is logged: on a running control plane a record that cannot be
#: written is a record that lies about its containers, which is worse.
STRICT_TRANSITIONS_ENV = "SPARK_PULSE_STRICT_TRANSITIONS"


def _guard_transition(before: dict[str, Any] | None, after: dict[str, Any]) -> None:
    """Hold every write to the run state machine (#205)."""
    from spark_pulse.tools import run_state

    refusal = run_state.check_transition(before, after)
    if refusal is None:
        return
    if os.environ.get(STRICT_TRANSITIONS_ENV):
        raise refusal
    logger.error("deployment record written outside the state machine: %s", refusal)


def _apply(row: DeploymentRow, record: dict[str, Any], fenced: bool = True) -> bool:
    """Copy ``record`` onto an existing row; ``False`` if nothing differed.

    Assigning an equal-but-distinct dict to a JSON column still marks the
    attribute dirty, so without this comparison a whole-set save that changed
    one deployment emits an UPDATE for every other one — on PostgreSQL a dead
    tuple and a WAL record per untouched deployment, on every backend a write
    amplification that grows with the size of the cluster rather than with the
    size of the change.
    """
    _guard_transition(row.record, record)
    changed = False
    for column, value in _fields_of(record).items():
        if getattr(row, column) != value:
            if not changed and fenced:
                # Only a write that changes something is fenced: a no-op save
                # must not take a lock on the lease row per untouched record.
                _fence(object_session(row))
            setattr(row, column, value)
            changed = True
    return changed


#: Recorded once the legacy file has been imported. Keyed in ``meta`` rather
#: than inferred from an empty table: deleting the last deployment empties the
#: table, and an import that re-ran then would resurrect everything.
_IMPORT_KEY = "deployments.imported_from_json"

#: Held for the whole check-claim-import, which every read and every write
#: begins with. ``mark_done`` is a read followed by an insert, so two threads
#: arriving together both see the key missing and both try to write it: one
#: gets the row, the other gets a primary-key violation out of what was
#: supposed to be a question. The startup reconcile and the first API request
#: are exactly that pair.
_IMPORT_LOCK = threading.Lock()


def _write_row(db, record: dict[str, Any], fenced: bool = True) -> None:
    """Store one record inside the caller's transaction.

    Get-then-write, not ``merge``: see the house rule in :mod:`spark_pulse.db`
    — merge chooses UPDATE from a load it performs itself and then matches
    nothing on PostgreSQL.
    """
    row = db.get(DeploymentRow, str(record.get("id") or ""))
    if row is None:
        db.add(_row_of(record, db, fenced))
    else:
        _apply(row, record, fenced)


def _may_import() -> bool:
    """Only the lease holder imports the legacy file (HA). A standby reads the
    table as it is, so a pending import never turns into a refused write."""
    from spark_pulse.tools import leadership

    from spark_pulse import cluster

    lease = leadership.current()
    if lease is not None:
        return not lease.ha or lease.holds()
    # No lease installed yet (start-up reads the state file before it exists):
    # in HA that is not a leader, so nothing imports until one holds the lease.
    return not cluster.ha_mode()


def _may_write() -> bool:
    """Whether this process may repair a record on a read path: a standby
    only reports what it read."""
    from spark_pulse.tools import leadership

    lease = leadership.current()
    return lease is None or not lease.ha or lease.is_leader()


def _migrate_from_json() -> None:
    """Import ``deployments.json`` once, if there is one and the table is empty.

    An upgrade must not look like an empty cluster. The file is left where it
    is rather than deleted — a downgrade should find it, and an operator
    should be able to see what was imported.
    """
    if is_done(_IMPORT_KEY):
        return
    if not _may_import():
        return
    with _IMPORT_LOCK:
        if is_done(_IMPORT_KEY):
            return  # another thread imported it while this one waited
        data = read_state_file(RECORDS_FILE, expect=list)
        if data is None:
            # No file to import, and nothing to remember: a fresh install must
            # not record an import it never did, or a file restored later is
            # ignored.
            return
        # Marker and rows in one transaction. Claiming first and writing
        # afterwards leaves a window in which the marker says the file was
        # taken while none of it was — and the marker is what stops it being
        # retried, so the records would be gone for good.
        try:
            with session_scope() as db:
                if not mark_done_within(db, _IMPORT_KEY, RECORDS_FILE.name):
                    return
                for record in data:
                    if isinstance(record, dict) and record.get("id"):
                        # Unfenced: a startup import is the holder's own and
                        # runs on the way to leading, before the lease is
                        # ready; a standby never gets here (_may_import).
                        _write_row(db, record, fenced=False)
        except IntegrityError:
            # A second control plane against the same PostgreSQL claimed it
            # between the read and the insert. Our whole transaction rolled
            # back — marker and rows together — and theirs stands.
            return
    logger.info(
        "imported %d deployment record(s) from %s into the state database",
        len(data),
        RECORDS_FILE,
    )


# ── The file ─────────────────────────────────────────────────────────────────


def load() -> list[dict[str, Any]]:
    """Every persisted record.

    A missing file means "nothing deployed yet" and yields ``[]``. A file that
    exists but cannot be read or parsed raises :class:`StateFileError` — an
    unreadable state file is not an empty cluster, and swallowing the error
    here is what lets a control plane tear down running work.
    """
    _migrate_from_json()
    with session_scope() as db:
        rows = list(db.execute(select(DeploymentRow)).scalars())
    data = [dict(row.record) for row in rows]
    for record in data:
        command = record.get("launch_command") if isinstance(record, dict) else None
        if command and _SENSITIVE_ENV_RE.search(command):
            record["launch_command"] = _redact(command)
            # Per row, not ``save(data)``. A redaction is a repair to the
            # records that need it, and a whole-set save here would delete
            # every deployment another thread created since this load began —
            # on the read path, which callers reasonably assume writes nothing
            # they did not ask for.
            if record.get("id") and _may_write():
                update(str(record["id"]), launch_command=record["launch_command"])
    return data


#: Held across every read-modify-write of the record file.
#:
#: Each individual write is already atomic, which is a different guarantee and
#: not the one that was missing: a reader never sees a torn file, but two
#: threads that each *load, change, save* will still lose one of the changes,
#: because the second writes back a list it read before the first landed.
#:
#: That is not theoretical here. A deploy runs its pull on a background thread
#: which updates the record as it goes, while the API thread can delete the
#: same deployment at any moment. The interleaving is:
#:
#:     pull thread   records = load()          # the deployment is in this list
#:     API thread    delete_deployment(...)    # filters it out, saves. Gone.
#:     pull thread   save(records)             # writes the deleted one back
#:
#: and it leaves a record with no container behind it — holding its port,
#: listed in the UI, and deletable only by someone who notices. Reentrant
#: because the mutating helpers call one another.
_MUTATION_LOCK = threading.RLock()


def transaction() -> AbstractContextManager[None]:
    """Serialise a read-modify-write of the record file.

    Every caller that loads records, changes them and saves them back must
    hold this for the whole sequence — not merely around the save, which is
    where the atomicity already is.
    """
    return _MUTATION_LOCK


def save(records: list[dict[str, Any]]) -> None:
    """Persist the whole record set, replacing what is stored.

    Kept because callers still hold the whole list — ``native_runtime`` loads
    it, changes it and saves it back — and because "the set is now exactly
    this" is a guarantee :func:`upsert` deliberately does not make: records
    absent from ``records`` are removed. The replacement happens in one
    transaction, so a reader sees the previous set or the new one.

    What it no longer does is *write* the whole set. Only rows that actually
    differ are updated, so the common shape — load the list, change one
    deployment, save it back — costs one row rather than the table.

    Under the mutex, because a save is one half of the read-modify-write the
    mutex exists to serialise, and a caller that holds it already re-enters
    harmlessly.
    """
    wanted = {
        str(r.get("id")): r for r in records if isinstance(r, dict) and r.get("id")
    }
    with transaction():
        with session_scope() as db:
            stored = {
                row.id: row for row in db.execute(select(DeploymentRow)).scalars()
            }
            for row_id, row in stored.items():
                if row_id not in wanted:
                    _fence(db)
                    db.delete(row)
            for record_id, record in wanted.items():
                row = stored.get(record_id)
                if row is None:
                    db.add(_row_of(record, db))
                else:
                    _apply(row, record)


# ── One row at a time ────────────────────────────────────────────────────────
#
# Everything above treats the record set as one value. That is the right shape
# for a caller that genuinely rewrote the set, and the wrong one for the case
# that actually dominates: a deploy changing the status of the single
# deployment it is running. These are that case, and they are the operations
# to reach for when the caller knows which record it touched.


def upsert(record: dict[str, Any]) -> None:
    """Store one record, leaving every other row exactly as it was.

    Unlike :func:`save`, this never deletes: a record that is not in the
    argument is one this call has no opinion about, not one to remove. That
    difference is the point — it is what makes a per-row write safe to issue
    from a caller holding a partial view of the set.
    """
    deployment_id = str(record.get("id") or "")
    if not deployment_id:
        # ``save`` skips these silently because they are noise in a whole set.
        # A per-row write of one is a caller bug that would otherwise look
        # like a successful write and lose the record.
        raise ValueError("a deployment record needs an id to be stored")
    with transaction():
        _migrate_from_json()
        with session_scope() as db:
            row = db.get(DeploymentRow, deployment_id)
            if row is None:
                db.add(_row_of(record, db))
            else:
                _apply(row, record)


def update(deployment_id: str, **fields: Any) -> dict[str, Any] | None:
    """Merge ``fields`` into one stored record. ``None`` if it is not there.

    This is a read-modify-write, which is precisely what the mutex exists for,
    so it happens inside the mutex and against what is *stored now* rather
    than against a copy the caller loaded earlier — a caller cannot use this
    to write a stale field back over somebody else's change, only the fields
    it named.

    The row is also selected ``FOR UPDATE``, which SQLAlchemy renders for
    PostgreSQL and omits for SQLite. The mutex serialises one process; the
    reason PostgreSQL is a supported backend at all is the day there is more
    than one, and a lock held in Python says nothing to the other process.
    """
    with transaction():
        _migrate_from_json()
        with session_scope() as db:
            row = db.get(DeploymentRow, deployment_id, with_for_update=True)
            if row is None:
                return None
            record = {**row.record, **fields}
            _apply(row, record)
            return record


def check_state_file() -> None:
    """Raise :class:`StateFileError` if the record file is unreadable.

    Startup calls this so the control plane refuses to come up with an empty
    view of the world while containers are still running.
    """
    # The JSON file is only consulted while it still exists, to import it.
    # Once state lives in the database, an unreadable *database* is what
    # engine() raises on, and it raises for the same reason: an unreadable
    # state store is not an empty cluster.
    read_state_file(RECORDS_FILE, expect=list)
    engine()


def get(deployment_id: str) -> dict[str, Any] | None:
    """One record by id, exactly as stored."""
    _migrate_from_json()
    with session_scope() as db:
        row = db.get(DeploymentRow, deployment_id)
        return dict(row.record) if row is not None else None


def delete(deployment_id: str) -> bool:
    """Drop a record. ``False`` when there was nothing to drop."""
    return delete_many([deployment_id]) == 1


def delete_many(deployment_ids: Iterable[str]) -> int:
    """Drop several records in one transaction; answers how many existed.

    Retention purging is the caller: naming the rows to remove keeps it from
    having to express "delete these three" as "the set is now these forty",
    which would also delete anything created while it was deciding.

    A record's event log goes with it. The log is that run's timeline and
    nothing else can reach it once the row is gone, so leaving it would be a
    table that only grows — best-effort, because failing to forget a timeline
    must not leave a record somebody asked to remove.
    """
    named = list(deployment_ids)
    with transaction():
        _migrate_from_json()
        removed = 0
        with session_scope() as db:
            for deployment_id in named:
                row = db.get(DeploymentRow, deployment_id)
                if row is not None:
                    _fence(db)
                    db.delete(row)
                    removed += 1
    for deployment_id in named:
        try:
            event_log.forget(deployment_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("could not forget events for %s: %s", deployment_id, exc)
    return removed


def purge_expired(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop terminal records older than ``job_retention_days``."""
    retention = config.job_retention_days
    if retention <= 0:
        return records
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention)
    kept: list[dict[str, Any]] = []
    expired: list[str] = []
    for record in records:
        if record.get("status") in ("stopped", "error"):
            stopped_at = record.get("stopped_at")
            if stopped_at:
                try:
                    ts = datetime.fromisoformat(stopped_at)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if ts < cutoff:
                        if record.get("id"):
                            expired.append(str(record["id"]))
                        continue
                except ValueError:
                    pass
        kept.append(record)
    if expired:
        # The rows this decided are expired, not "the set is now ``kept``":
        # purging runs on the list path, so the set it would write back was
        # read before the purge started and would take a deployment created
        # since with it.
        delete_many(expired)
    return kept
