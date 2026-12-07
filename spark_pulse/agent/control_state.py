"""The control plane's durable term.

Everything here is one place on purpose. #284 replaces the source of the term
with the lease row (a term changes on a change of holder, not on every start),
and nothing outside this module should need to notice.

The term lives in the ``meta`` table, so there is no schema change. (The
cluster id is not stored at all: it is a digest of the CA's public key, see
``identity.cluster_id_of``.) The term is advanced with a compare-and-swap ``UPDATE`` rather than a lock: it behaves
the same on SQLite and PostgreSQL, and two processes constructing a hub at once
each win a distinct value or retry.
"""

from __future__ import annotations

import logging
import time

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError, OperationalError

from spark_pulse import db

logger = logging.getLogger(__name__)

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


def current_term() -> int:
    with db.session_scope() as session:
        row = session.get(db.Meta, TERM_KEY)
        return _parse(row.value) if row is not None else 0


class TermCorrupt(RuntimeError):
    """``control.term`` holds something that is not a non-negative integer."""


def _parse(value: str) -> int:
    """The stored term. A damaged value is an error, never a quiet zero: a
    reset would hand out terms agents have already seen. An operator repairs
    the row, or runs ``spark-pulse-agent --reset-epoch`` on the nodes."""
    try:
        term = int(value)
    except ValueError:
        term = -1
    if term < 0:
        _log_corrupt(value)
        raise TermCorrupt(f"meta {TERM_KEY} holds {value!r}")
    return term


#: A corrupt term is logged every time it is hit, but no faster than this.
CORRUPT_LOG_INTERVAL = 60.0
_last_corrupt_log = float("-inf")


def _log_corrupt(value: str) -> None:
    global _last_corrupt_log
    now = time.monotonic()
    if now - _last_corrupt_log >= CORRUPT_LOG_INTERVAL:
        _last_corrupt_log = now
        logger.error(
            "meta %s holds %r, which is not a term; repair it (or reset the "
            "nodes' epoch with `spark-pulse-agent --reset-epoch`) before "
            "starting this control plane",
            TERM_KEY,
            value,
        )


_BUSY = ("locked", "busy", "deadlock", "could not serialize", "lock timeout")


def _is_busy(exc: OperationalError) -> bool:
    """A lock or busy condition, which a retry can clear; nothing else can."""
    text = str(exc).lower()
    return any(marker in text for marker in _BUSY)


def check_floor(floor: int, current: int) -> None:
    """Refuse a floor that would move the term by more than :data:`MAX_TERM_JUMP`."""
    if floor > current and floor - current > MAX_TERM_JUMP:
        raise TermFloorRefused(
            f"a node reports epoch {floor}, which is more than {MAX_TERM_JUMP} "
            f"above this control plane's term {current}"
        )


def next_term(floor: int = 0, base: int = 0) -> int:
    """Advance and return the term: ``max(stored, floor) + 1``, atomically.

    Strictly greater than anything this database has handed out, and than the
    floor. ``base`` is a term the caller already holds: the cap on one jump is
    measured from the larger of it and the stored one. Raises :class:`TermFloorRefused` when the floor is above the cap.
    """
    last: Exception | None = None
    for attempt in range(_ATTEMPTS):
        try:
            with db.session_scope() as session:
                row = session.get(db.Meta, TERM_KEY)
                stored = _parse(row.value) if row is not None else 0
                check_floor(floor, max(stored, base))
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
        except IntegrityError as exc:
            last = exc
            _pause(attempt)  # another process created the row first
            continue
        except OperationalError as exc:
            if not _is_busy(exc):
                raise
            last = exc
            _pause(attempt)  # the database was busy
            continue
        _pause(attempt)  # lost the race to another process; read again
    raise RuntimeError("could not advance the control plane's term") from last
