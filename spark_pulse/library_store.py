"""Custom recipes, custom mods, installed OCI recipes and ``registries.yaml``
shared across control-plane replicas (#314).

Outside HA mode (``cluster.ha_mode()``) none of this runs: the directories and
``registries.yaml`` under ``~/.config/spark-pulse`` are the only copy, as
before, and no row is ever written or read.

In HA mode the database is the source and each replica's files are a
rendering of it, so every reader keeps reading files:

* One row per file, keyed by ``(kind, relative path)`` with its bytes and a
  SHA-256. A mod is the rows under its directory; an installed OCI recipe and
  its ``.yaml.meta`` sidecar are two rows, so what a run record's
  ``oci-<stem>`` id resolves to is the same on every replica.
* :func:`sync_to_files` runs on acquiring the lease: the one-time import of
  this replica's files (recorded in ``meta``; the files stay where they are,
  and the one-time slug rename of installed recipes runs *before* it, so the
  rows only ever hold slug stems), then :func:`pull`, which makes each
  directory equal the rows (a file another replica deleted goes).
* A mutation, wrapped in :func:`synced`, pulls first and pushes after, at the
  functions every writer already funnels through; a standby's request is
  proxied to the leader, so only the leader writes.

The OCI collection cache is per machine and is not here.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from sqlalchemy import Float, LargeBinary, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from spark_pulse import cluster, db

logger = logging.getLogger(__name__)

__all__ = [
    "IMPORTED_KEY",
    "CUSTOM_RECIPES",
    "CUSTOM_MODS",
    "OCI_RECIPES",
    "REGISTRIES",
    "LibraryFileRow",
    "register",
    "synced",
    "push",
    "pull",
    "import_files",
    "sync_to_files",
]

#: ``meta`` key set by the one-time import of the files.
IMPORTED_KEY = "cluster.library_imported"

CUSTOM_RECIPES = "custom-recipes"
CUSTOM_MODS = "custom-mods"
OCI_RECIPES = "oci-recipes"
REGISTRIES = "registries"


class LibraryFileRow(db.Base):
    """One file of the shared library: its place under its kind's root, bytes
    and hash."""

    __tablename__ = "cluster_library_files"

    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    path: Mapped[str] = mapped_column(String(400), primary_key=True)
    content: Mapped[bytes] = mapped_column(LargeBinary, default=b"")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[float] = mapped_column(Float, default=0.0)


@dataclass
class _Kind:
    root: Callable[[], Path]
    #: Only these relative paths belong to the kind (``registries.yaml`` sits
    #: in a directory that holds other things).
    only: Callable[[], set[str]] | None = None
    #: Runs on the files before the one-time import (the slug rename).
    prepare: Callable[[], object] | None = None


_KINDS: dict[str, _Kind] = {}


def register(
    kind: str,
    root: Callable[[], Path],
    *,
    only: Callable[[], set[str]] | None = None,
    prepare: Callable[[], object] | None = None,
) -> None:
    """Name where a kind's files live. ``root`` is read per call: callers and
    tests may move the directory."""
    _KINDS[kind] = _Kind(root, only, prepare)


def _custom_files():
    # Read per call: ``custom_files`` imports this module for :func:`synced`.
    from spark_pulse.tools import custom_files

    return custom_files


register(CUSTOM_RECIPES, lambda: _custom_files().custom_recipes_dir())
register(CUSTOM_MODS, lambda: _custom_files().custom_mods_dir())


def _scan(kind: str) -> dict[str, bytes]:
    """Every file of the kind on disk, by posix path. Hidden files (an atomic
    write's temporary file) are not part of the library."""
    spec = _KINDS[kind]
    root = spec.root()
    only = spec.only() if spec.only else None
    found: dict[str, bytes] = {}
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        name = rel.as_posix()
        if only is not None and name not in only:
            continue
        found[name] = path.read_bytes()
    return found


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _kinds(kinds: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(k for k in (kinds or tuple(_KINDS)) if k in _KINDS)


def _settle() -> None:
    """Once the rows have been written or rendered, the cluster has a library
    and a replica's older files must never be imported over a deletion."""
    try:
        db.mark_done(IMPORTED_KEY)
    except IntegrityError:
        pass  # another replica marked it at the same moment


# -- disk -> rows ----------------------------------------------------------------


def push(*kinds: str) -> int:
    """Make the rows equal the files of ``kinds``: upsert what differs, delete
    what is gone. Returns the number of rows touched."""
    changed = 0
    _settle()
    for kind in _kinds(kinds):
        files = _scan(kind)
        now = time.time()
        with db.session_scope() as session:
            held = {
                row.path: row
                for row in session.scalars(
                    select(LibraryFileRow).where(LibraryFileRow.kind == kind)
                )
            }
            for path, data in files.items():
                row = held.get(path)
                digest = _sha(data)
                if row is None:
                    session.add(
                        LibraryFileRow(
                            kind=kind,
                            path=path,
                            content=data,
                            sha256=digest,
                            updated_at=now,
                        )
                    )
                    changed += 1
                elif row.sha256 != digest:
                    row.content, row.sha256, row.updated_at = data, digest, now
                    changed += 1
            for path in held.keys() - files.keys():
                session.execute(
                    delete(LibraryFileRow).where(
                        LibraryFileRow.kind == kind, LibraryFileRow.path == path
                    )
                )
                changed += 1
    return changed


# -- rows -> disk ----------------------------------------------------------------


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _prune(root: Path, directory: Path) -> None:
    """Remove the directories a deletion left empty, never ``root`` itself."""
    while directory != root and root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def pull(*kinds: str) -> int:
    """Make the files of ``kinds`` equal the rows: write what differs, remove
    what the rows do not hold. Returns the number of files touched."""
    changed = 0
    if db.is_done(IMPORTED_KEY) is False:
        # Rows we are about to render exist only if somebody wrote them.
        with db.session_scope() as session:
            if session.scalars(select(LibraryFileRow).limit(1)).first() is not None:
                _settle()
    for kind in _kinds(kinds):
        root = _KINDS[kind].root()
        with db.session_scope() as session:
            hashes = dict(
                session.execute(
                    select(LibraryFileRow.path, LibraryFileRow.sha256).where(
                        LibraryFileRow.kind == kind
                    )
                ).all()
            )
        local = {name: _sha(data) for name, data in _scan(kind).items()}
        stale = [name for name, digest in hashes.items() if local.get(name) != digest]
        contents: dict[str, bytes] = {}
        if stale:
            with db.session_scope() as session:
                for row in session.scalars(
                    select(LibraryFileRow).where(
                        LibraryFileRow.kind == kind, LibraryFileRow.path.in_(stale)
                    )
                ):
                    contents[row.path] = bytes(row.content)
        for name, data in contents.items():
            _write(root / name, data)
            changed += 1
        extra = sorted(local.keys() - hashes.keys())
        if extra:
            logger.warning(
                "removing %d %s file(s) the cluster store does not hold: %s",
                len(extra),
                kind,
                ", ".join(extra[:5]),
            )
        for name in extra:
            (root / name).unlink(missing_ok=True)
            changed += 1
            _prune(root, (root / name).parent)
    return changed


# -- the one-time import -----------------------------------------------------------


def import_files() -> bool:
    """Take this replica's files into the rows, once per cluster.

    True when it imported. Nothing to import writes no marker, so a replica that
    does hold files can still be the first. The files are left where they are.
    """
    if db.is_done(IMPORTED_KEY):
        return False
    for kind in _kinds(()):
        prepare = _KINDS[kind].prepare
        if prepare is not None:
            prepare()
    scanned = {kind: _scan(kind) for kind in _kinds(())}
    if not any(scanned.values()):
        return False
    now = time.time()
    try:
        with db.session_scope() as session:
            if not db.mark_done_within(session, IMPORTED_KEY, str(int(now))):
                return False
            for kind, files in scanned.items():
                for path, data in files.items():
                    session.add(
                        LibraryFileRow(
                            kind=kind,
                            path=path,
                            content=data,
                            sha256=_sha(data),
                            updated_at=now,
                        )
                    )
    except IntegrityError:
        return False  # another replica imported at the same moment
    logger.info("imported this replica's recipes, mods and registries")
    return True


def sync_to_files() -> None:
    """What a replica does on acquiring the lease (HA only)."""
    if not cluster.ha_mode():
        return
    import_files()
    pull()


# -- mutations ---------------------------------------------------------------------

_depth = threading.local()


def synced(*kinds: str):
    """Decorate a function that changes files of ``kinds``: in HA mode, pull
    before it runs and push after, so the rows follow the write. A call nested
    in another decorated one does neither (the outermost does)."""

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            if getattr(_depth, "n", 0) or not cluster.ha_mode():
                return fn(*args, **kwargs)
            pull(*kinds)
            _depth.n = 1
            try:
                return fn(*args, **kwargs)
            finally:
                _depth.n = 0
                push(*kinds)

        return inner

    return wrap
