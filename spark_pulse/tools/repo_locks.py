"""One copy of a model's repository at a time, and who may delete it.

A repository is touched by a copy to a node, a narrowing, a deletion and the
download that fills it, and two of them at once lose files: two syncs of one
model to one node publish over each other, and a deletion under a copy leaves
the node with half a snapshot. Each of those holds the repository's lock for as
long as it works. The lock is not re-entrant, and a caller that already holds
it says so (``replicate_to_nodes(lock_held=True)``) rather than taking it twice.

Not swapped by simulation: a lock is a lock, and the mock models take the same
one so the simulation refuses what the real code does.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Iterator

__all__ = [
    "RepoBusy",
    "ModelInUse",
    "claim",
    "repo_lock",
    "exclusive_for_deletion",
]


class RepoBusy(ValueError):
    """Something else holds the repository: a conflict, to be retried later."""


class ModelInUse(ValueError):
    """A run reads the model, or whether one does could not be told."""


_locks: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def repo_lock(repo: str) -> threading.Lock:
    """The lock of one repository, made on first use.

    Keyed without regard to case: the hub names a repository one way and a
    recipe may spell it another, and both must find the same lock.
    """
    key = str(repo).strip().casefold()
    with _guard:
        return _locks.setdefault(key, threading.Lock())


@contextmanager
def claim(repo: str, what: str) -> Iterator[None]:
    """Hold ``repo`` for the block, or raise ``ValueError`` at once when
    something else does: a caller that waited here would hold a request thread
    for as long as a copy of 26 GB takes."""
    lock = repo_lock(repo)
    if not lock.acquire(blocking=False):
        raise RepoBusy(
            f"{repo} is being copied or narrowed right now; {what} when that has "
            "finished"
        )
    try:
        yield
    finally:
        lock.release()


def runs_reading(model_id: str) -> list[str]:
    """Ids of the runs that may be reading ``model_id``.

    The one answer model deletion and narrowing share
    (``narrowing.others_using``): any run not stopped or errored counts, a run
    that names no model counts for every model, and records that cannot be read
    raise rather than answer "none".
    """
    from spark_pulse.tools.backends.docker import narrowing

    return narrowing.others_using(model_id, "")


@contextmanager
def exclusive_for_deletion(model_id: str) -> Iterator[None]:
    """Hold ``model_id``'s repository for a deletion, after checking nothing
    reads it. Raises ``ValueError`` saying why not."""
    with claim(model_id, "delete it again"):
        try:
            users = runs_reading(model_id)
        except Exception as exc:  # noqa: BLE001 — unreadable is not "unused"
            raise ModelInUse(
                f"Cannot tell whether a run uses {model_id}, so it was not "
                f"deleted: {exc}"
            ) from exc
        if users:
            raise ModelInUse(
                f"Model {model_id} is in use by deployment(s): {', '.join(users)}"
            )
        yield
