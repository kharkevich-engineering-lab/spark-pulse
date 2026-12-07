"""The control plane's durable identity: a cluster id and a monotonic term.

Everything here is one place on purpose. #284 replaces the source of the term
with the lease row (a term changes on a change of holder, not on every start),
and nothing outside this module should need to notice.

Both values live in the ``meta`` table, so there is no schema change. The term
is advanced with a compare-and-swap ``UPDATE`` rather than a lock: it behaves
the same on SQLite and PostgreSQL, and two processes constructing a hub at once
each win a distinct value or retry.
"""

from __future__ import annotations

import logging
import time
import uuid

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, OperationalError

from spark_pulse import db

logger = logging.getLogger(__name__)

CLUSTER_KEY = "control.cluster_id"
TERM_KEY = "control.term"

#: The largest jump one ``Hello.known_epoch`` may cause. A single hostile or
#: confused agent must not be able to pin the term near the top of a u64.
MAX_TERM_JUMP = 2**32

_U64_MAX = 2**64 - 1
_ATTEMPTS = 50
#: Pause between retries of a lost race or a locked database, growing to a cap.
_BACKOFF = 0.01
_BACKOFF_MAX = 0.2


def _pause(attempt: int) -> None:
    time.sleep(min(_BACKOFF * (attempt + 1), _BACKOFF_MAX))


class TermFloorRefused(ValueError):
    """A floor too far above the current term to be believed."""


def cluster_id() -> str:
    """The cluster's id: created once, the same on every later start.

    A row that exists and is empty (damage, or a hand edit) is filled by a
    compare-and-swap, so two processes cannot each fill it differently.
    """
    for attempt in range(_ATTEMPTS):
        try:
            with db.session_scope() as session:
                row = session.get(db.Meta, CLUSTER_KEY)
                if row is not None and row.value:
                    return row.value
                new = str(uuid.uuid4())
                if row is None:
                    session.add(db.Meta(key=CLUSTER_KEY, value=new))
                else:
                    session.execute(
                        update(db.Meta)
                        .where(db.Meta.key == CLUSTER_KEY, db.Meta.value == "")
                        .values(value=new)
                    )
        except (IntegrityError, OperationalError):
            _pause(attempt)  # another process won, or the database was busy
        # Either we just wrote it, or another process did; read it back.
    raise RuntimeError("could not settle the cluster id")


def current_term() -> int:
    with db.session_scope() as session:
        row = session.get(db.Meta, TERM_KEY)
        return _parse(row.value) if row is not None else 0


def _parse(value: str) -> int:
    try:
        return max(0, int(value))
    except ValueError:
        return 0


def check_floor(floor: int, current: int) -> None:
    """Refuse a floor that would move the term by more than :data:`MAX_TERM_JUMP`."""
    if floor > current and floor - current > MAX_TERM_JUMP:
        raise TermFloorRefused(
            f"a node reports epoch {floor}, which is more than {MAX_TERM_JUMP} "
            f"above this control plane's term {current}"
        )


def next_term(floor: int = 0) -> int:
    """Advance and return the term: ``max(stored, floor) + 1``, atomically.

    Strictly greater than anything this database has handed out, and than the
    floor. Raises :class:`TermFloorRefused` when the floor is above the cap.
    """
    for attempt in range(_ATTEMPTS):
        try:
            with db.session_scope() as session:
                row = session.get(db.Meta, TERM_KEY)
                stored = _parse(row.value) if row is not None else 0
                check_floor(floor, stored)
                new = max(stored, floor) + 1
                if new > _U64_MAX:
                    raise TermFloorRefused("the term would overflow a u64")
                if row is None:
                    session.add(db.Meta(key=TERM_KEY, value=str(new)))
                    won = True
                else:
                    result = session.execute(
                        update(db.Meta)
                        .where(db.Meta.key == TERM_KEY, db.Meta.value == row.value)
                        .values(value=str(new))
                    )
                    won = result.rowcount == 1
            if won:
                return new
        except (IntegrityError, OperationalError):
            _pause(attempt)  # another process created the row, or the database was busy
            continue
        _pause(attempt)  # lost the race to another process; read again
    raise RuntimeError("could not advance the control plane's term")
