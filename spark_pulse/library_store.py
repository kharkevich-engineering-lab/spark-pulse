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
  functions every writer already funnels through. Only the leader does: a
  standby's request is proxied to the leader, and a call that reaches a standby
  anyway changes its own files and touches no row. A per-kind process lock and
  PostgreSQL advisory lock is held for the whole pull-run-push. A kind with no
  rows is imported from this replica before it is pulled (markers are per kind
  and land in the same transaction as the rows), so a replica joining later
  contributes its files, and a file the rows do not hold is *moved* to
  ``~/.config/spark-pulse/library-pruned/<UTC stamp>/<kind>/``, never deleted.
* ``registries.yaml`` holds registry credentials, so its rows are sealed under
  the cluster key's ``config-secrets`` subkey, as the settings secrets are.

The OCI collection cache is per machine and is not here.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import logging
import os
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from sqlalchemy import Float, LargeBinary, String, delete, select, text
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
    "import_kind",
    "sync_to_files",
]

#: ``meta`` key set by the one-time import of the files.
IMPORTED_KEY = "cluster.library_imported"
_PURPOSE = "config-secrets"
_LOCK_KEY = 0x53504C42  # "SPLB"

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
    #: Rows hold the content sealed (a kind that carries credentials).
    sealed: bool = False


_KINDS: dict[str, _Kind] = {}


def register(
    kind: str,
    root: Callable[[], Path],
    *,
    only: Callable[[], set[str]] | None = None,
    prepare: Callable[[], object] | None = None,
    sealed: bool = False,
) -> None:
    """Name where a kind's files live. ``root`` is read per call: callers and
    tests may move the directory."""
    _KINDS[kind] = _Kind(root, only, prepare, sealed)


def _custom_files():
    # Read per call: ``custom_files`` imports this module for :func:`synced`.
    from spark_pulse.tools import custom_files

    return custom_files


register(CUSTOM_RECIPES, lambda: _custom_files().custom_recipes_dir())
register(CUSTOM_MODS, lambda: _custom_files().custom_mods_dir())


#: What a row may hold: the path column's width, and a file size no recipe,
#: mod or patch comes near. A file past either is skipped with a warning, so
#: one bad file cannot fail the whole import. A skipped file is *present*: it
#: never costs its row and is never overwritten or moved.
MAX_PATH = 400
MAX_BYTES = 8 * 1024 * 1024


def _readable(path: Path, name: str) -> bytes | None:
    if len(name) > MAX_PATH:
        logger.warning("not sharing %s: its path is longer than %d", name, MAX_PATH)
        return None
    try:
        if path.stat().st_size > MAX_BYTES:
            logger.warning("not sharing %s: larger than %d bytes", name, MAX_BYTES)
            return None
        return path.read_bytes()
    except OSError as exc:
        logger.warning("not sharing %s: %s", name, exc)
        return None


def _scan_full(kind: str) -> tuple[dict[str, bytes], set[str]]:
    """``(files, skipped)``: every file of the kind on disk by posix path, and
    the names that are there but cannot be shared (too big, path too long,
    unreadable, a broken symlink). Hidden files (an atomic write's temporary
    file) are not part of the library; a symlink to a regular file is, as it is
    to every reader."""
    spec = _KINDS[kind]
    root = spec.root()
    found: dict[str, bytes] = {}
    skipped: set[str] = set()
    if spec.only is not None:
        paths = [(root / name, name) for name in sorted(spec.only())]
    else:
        if not root.is_dir():
            return found, skipped
        paths = []
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if not any(part.startswith(".") for part in rel.parts):
                paths.append((path, rel.as_posix()))
    for path, name in paths:
        if path.is_dir() or not os.path.lexists(path):
            continue
        data = _readable(path, name) if path.is_file() else None
        if data is None:
            skipped.add(name)
        else:
            found[name] = data
    return found, skipped


def row_paths(kind: str) -> set[str]:
    """The paths the shared rows hold for ``kind``: a read, with no lock and no
    pull, for a caller that only wants to know whether it has work to do."""
    with db.session_scope() as session:
        return set(
            session.scalars(
                select(LibraryFileRow.path).where(LibraryFileRow.kind == kind)
            ).all()
        )


def _scan(kind: str) -> dict[str, bytes]:
    return _scan_full(kind)[0]


def _digest(kind: str, data: bytes) -> str:
    """What a row's ``sha256`` holds. A sealed kind gets a keyed hash, so the
    database holds nothing that confirms a guessed token."""
    if _KINDS[kind].sealed:
        return hmac.new(cluster.subkey(_PURPOSE), data, hashlib.sha256).hexdigest()
    return hashlib.sha256(data).hexdigest()


def _aad(kind: str, path: str) -> bytes:
    return f"{kind}\0{path}".encode()


def _encode(kind: str, path: str, data: bytes) -> bytes:
    if _KINDS[kind].sealed:
        return cluster.seal(_PURPOSE, data, _aad(kind, path)).encode()
    return data


def _decode(kind: str, path: str, content: bytes) -> bytes:
    if _KINDS[kind].sealed:
        return cluster.unseal(_PURPOSE, bytes(content).decode(), _aad(kind, path))
    return bytes(content)


def _kinds(kinds: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(k for k in (kinds or tuple(_KINDS)) if k in _KINDS)


def _marker(kind: str) -> str:
    return f"{IMPORTED_KEY}.{kind}"


# -- disk -> rows ----------------------------------------------------------------


def push(*kinds: str) -> int:
    """Make the rows equal the files of ``kinds``: upsert what differs, delete
    the rows of files that are truly absent. Returns the rows touched.

    The kind's marker is set in the same transaction as its rows, so the
    cluster is never marked as holding a library it has no rows for.
    """
    changed = 0
    for kind in _kinds(kinds):
        files, skipped = _scan_full(kind)
        now = time.time()
        with db.session_scope() as session:
            db.mark_done_within(session, _marker(kind), str(int(now)))
            held = {
                row.path: row
                for row in session.scalars(
                    select(LibraryFileRow).where(LibraryFileRow.kind == kind)
                )
            }
            for path, data in files.items():
                row = held.get(path)
                digest = _digest(kind, data)
                if row is None:
                    session.add(
                        LibraryFileRow(
                            kind=kind,
                            path=path,
                            content=_encode(kind, path, data),
                            sha256=digest,
                            updated_at=now,
                        )
                    )
                    changed += 1
                elif row.sha256 != digest:
                    row.content = _encode(kind, path, data)
                    row.sha256, row.updated_at = digest, now
                    changed += 1
            for path in held.keys() - files.keys() - skipped:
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
        # registries.yaml holds registry credentials: owner only.
        os.chmod(tmp, 0o600 if path.name == "registries.yaml" else 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _prune(root: Path, directory: Path) -> None:
    """Remove the directories a removal left empty, never ``root`` itself."""
    while directory != root and root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def pruned_dir() -> Path:
    """Where a file the rows do not hold is moved to, never deleted."""
    return Path.home() / ".config" / "spark-pulse" / "library-pruned"


def _set_aside(kind: str, root: Path, name: str, stamp: str) -> Path:
    """Move ``root/name`` under ``library-pruned/<UTC stamp>/<kind>/<name>``
    (directories 0700). The file keeps its bytes; an operator can put it back."""
    target = pruned_dir() / stamp / kind / name
    for directory in (pruned_dir(), pruned_dir() / stamp):
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
    target.parent.mkdir(parents=True, exist_ok=True)
    source = root / name
    try:
        os.replace(source, target)
    except OSError:  # another filesystem: copy, then remove
        import shutil

        shutil.copy2(source, target, follow_symlinks=True)
        source.unlink()
    return target


def pull(*kinds: str) -> int:
    """Make the files of ``kinds`` equal the rows: write what differs, and move
    aside (never delete) what the rows do not hold. A kind with no rows and no
    marker contributes this replica's files first. Returns the files touched."""
    from datetime import datetime, timezone

    changed = 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for kind in _kinds(kinds):
        import_kind(kind)
        root = _KINDS[kind].root()
        with db.session_scope() as session:
            hashes = dict(
                session.execute(
                    select(LibraryFileRow.path, LibraryFileRow.sha256).where(
                        LibraryFileRow.kind == kind
                    )
                ).all()
            )
        files, skipped = _scan_full(kind)
        local = {name: _digest(kind, data) for name, data in files.items()}
        stale = [
            name
            for name, digest in hashes.items()
            if local.get(name) != digest and name not in skipped
        ]
        contents: dict[str, bytes] = {}
        if stale:
            with db.session_scope() as session:
                for row in session.scalars(
                    select(LibraryFileRow).where(
                        LibraryFileRow.kind == kind, LibraryFileRow.path.in_(stale)
                    )
                ):
                    contents[row.path] = _decode(kind, row.path, row.content)
        for name, data in contents.items():
            _write(root / name, data)
            changed += 1
        extra = sorted(local.keys() - hashes.keys())
        if extra and not db.is_done(_marker(kind)):
            logger.warning("not pruning %s: nothing of it is shared yet", kind)
            extra = []
        for name in extra:
            target = _set_aside(kind, root, name, stamp)
            logger.warning(
                "%s/%s is not in the cluster store; moved it to %s", kind, name, target
            )
            changed += 1
            _prune(root, (root / name).parent)
    return changed


# -- the one-time import -----------------------------------------------------------


def import_kind(kind: str) -> bool:
    """Take this replica's files of one kind into the rows, once per kind.

    True when it imported. Nothing to import writes no marker, so a replica
    that does hold files can still be the first for that kind, and a replica
    joining later contributes the kinds the cluster has no rows for. The marker
    lands in the same transaction as the rows. The files stay where they are.
    """
    if db.is_done(_marker(kind)):
        return False
    prepare = _KINDS[kind].prepare
    if prepare is not None:
        prepare()
    files = _scan(kind)
    if not files:
        return False
    now = time.time()
    try:
        with db.session_scope() as session:
            if not db.mark_done_within(session, _marker(kind), str(int(now))):
                return False
            for path, data in files.items():
                session.add(
                    LibraryFileRow(
                        kind=kind,
                        path=path,
                        content=_encode(kind, path, data),
                        sha256=_digest(kind, data),
                        updated_at=now,
                    )
                )
    except IntegrityError:
        return False  # another replica imported at the same moment
    logger.info("imported this replica's %s into the database", kind)
    return True


def import_files() -> bool:
    """:func:`import_kind` for every kind. True when any imported."""
    return any([import_kind(kind) for kind in _kinds(())])


def sync_to_files() -> None:
    """What a replica does on acquiring the lease (HA only)."""
    if not cluster.ha_mode():
        return
    import_files()
    pull()


# -- mutations ---------------------------------------------------------------------

#: Per kind, so an OCI write blocks other OCI writes and nothing else. Nothing
#: is fetched over the network while one is held: the OCI paths fetch first and
#: take :func:`syncing` around their writes only.
_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()
_frame = threading.local()


def _lock_of(kind: str) -> threading.RLock:
    with _locks_guard:
        return _locks.setdefault(kind, threading.RLock())


def _leader() -> bool:
    from spark_pulse.tools import leadership

    return leadership.is_leader()


@contextlib.contextmanager
def _advisory(kind: str):
    """Across replicas: a PostgreSQL session advisory lock for one kind
    (nothing on SQLite, which is one process)."""
    engine = db.engine()
    if engine.dialect.name != "postgresql":
        yield
        return
    key = _LOCK_KEY ^ zlib.crc32(kind.encode())
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": key})
        try:
            yield
        finally:
            try:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
            except Exception:
                logger.exception("could not release the library lock")
                conn.invalidate()


class PartialPush(Exception):
    """A change reached the cluster store for some kinds and not for others.

    The kinds that pushed keep the change (their rows have it); the rest were
    put back as they were. ``__cause__`` is the push that failed, and
    ``pushed``/``failed`` name the kinds on each side.
    """

    def __init__(self, pushed: list[str], failed: list[str], cause: BaseException):
        self.pushed = sorted(pushed)
        self.failed = sorted(failed)
        self.cause = cause
        # args carry the constructor's arguments, so a copy or a pickle rebuilds it
        super().__init__(self.pushed, self.failed, cause)

    def __str__(self) -> str:
        return (
            f"the change is partial: {self.pushed} reached the cluster store, "
            f"{self.failed} did not ({self.cause})"
        )


def _restore(snapshots: dict[str, dict[str, bytes]]) -> None:
    """Put the files of each kind back as the snapshot had them: a file the body
    created goes, one it changed or removed returns with its prior bytes. A
    failed mutation must not leave this replica's files ahead of the rows."""
    for kind, before in snapshots.items():
        try:
            root = _KINDS[kind].root()
            now, _ = _scan_full(kind)
            for name in sorted(now.keys() - before.keys()):
                (root / name).unlink(missing_ok=True)
                _prune(root, (root / name).parent)
            for name, data in before.items():
                if now.get(name) != data:
                    _write(root / name, data)
        except Exception:
            logger.exception("could not restore %s after a failed change", kind)


def checkpoint(*kinds: str) -> dict[str, dict[str, bytes]]:
    """The files of ``kinds`` as they are now, for :func:`rollback`: a step
    inside a frame that may fail on its own (one collection of a batch)."""
    return {k: _scan(k) for k in _kinds(kinds)}


def rollback(snapshots: dict[str, dict[str, bytes]]) -> None:
    """Put the files back as a :func:`checkpoint` had them."""
    _restore(snapshots)


def frame_blocks(kind: str) -> bool:
    """True when taking ``kind`` now, inside another kind's frame, would break
    the lock order (names ascending): the frame holds a kind that sorts after
    it and not ``kind`` itself. A caller that can wait does (a sweep that runs
    on every listing is done at the next one)."""
    active = getattr(_frame, "kinds", None)
    if active is None or kind in active or not cluster.ha_mode() or not _leader():
        return False
    return any(k > kind for k in active)


@contextlib.contextmanager
def pulling(*kinds: str):
    """In HA mode, on the leader: take each kind's lock and pull it, run the
    body, push nothing. For a caller that must read the current rows before it
    decides what to fetch. Inside a frame it adds nothing."""
    if not cluster.ha_mode() or not _leader() or getattr(_frame, "kinds", None):
        yield
        return
    with contextlib.ExitStack() as stack:
        for kind in sorted(_kinds(kinds)):
            stack.enter_context(_lock_of(kind))
            stack.enter_context(_advisory(kind))
        pull(*kinds)
        yield


@contextlib.contextmanager
def syncing(*kinds: str):
    """In HA mode, on the leader: take each kind's lock (in name order), import
    what the cluster lacks, pull ``kinds``, run the body, push every kind it
    touched, and only when the body returned. An exception pushes nothing,
    puts the files the body changed back as they were, and propagates as it
    was. Elsewhere the body runs on the local files alone. Nested use locks
    and pulls the kinds it adds and the outermost pushes the union."""
    if not cluster.ha_mode() or not _leader():
        yield
        return
    active = getattr(_frame, "kinds", None)
    if active is not None:
        added = [k for k in _kinds(kinds) if k not in active]
        with contextlib.ExitStack() as stack:
            for kind in sorted(added):
                stack.enter_context(_lock_of(kind))
                stack.enter_context(_advisory(kind))
            if added:
                pull(*added)
                _frame.snapshots.update({k: _scan(k) for k in added})
                active.update(added)
            yield
        return
    mine = set(_kinds(kinds))
    with contextlib.ExitStack() as stack:
        for kind in sorted(mine):
            stack.enter_context(_lock_of(kind))
            stack.enter_context(_advisory(kind))
        if mine:
            pull(*mine)
        _frame.kinds = mine
        _frame.snapshots = {k: _scan(k) for k in mine}
        done = False
        before = _frame.snapshots
        try:
            yield
            done = True
        except BaseException:
            _restore(before)
            raise
        finally:
            _frame.kinds = None
            _frame.snapshots = {}
            # Only a mutation that succeeded is pushed: a failed one propagates
            # unchanged and the rows stay as they were. A push that then fails
            # is logged and raised, so the caller never believes it was shared.
            # A kind whose files the body left as it found them (the pull made
            # them equal the rows) has nothing to push.
            if done:
                changed: list[str] = []
                pushed: list[str] = []
                try:
                    changed = [k for k, was in before.items() if _scan(k) != was]
                    for kind in sorted(changed):
                        push(kind)
                        pushed.append(kind)
                except Exception as exc:
                    logger.exception(
                        "could not push %s to the cluster store", sorted(mine)
                    )
                    # The caller is told the change was not shared, so this
                    # replica's files must not stay ahead of the rows: put the
                    # kinds that did not push back as they were. A kind that
                    # already pushed stays (its rows have the change), and the
                    # error says the change is partial.
                    try:
                        _restore({k: before[k] for k in changed if k not in pushed})
                    except Exception:
                        logger.exception("could not restore after a failed push")
                    if pushed:
                        raise PartialPush(
                            pushed, sorted(set(changed) - set(pushed)), exc
                        ) from exc
                    raise


def synced(*kinds: str):
    """Decorate a function that changes files of ``kinds`` (see :func:`syncing`)."""

    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            with syncing(*kinds):
                return fn(*args, **kwargs)

        return inner

    return wrap
