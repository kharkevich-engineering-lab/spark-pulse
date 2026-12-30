"""The one database, and the one place that decides which database it is.

``docs/design/cluster-agent-plan.md`` §3.3 chose this: *"SQLite in WAL mode replaces
the JSON file as the source of truth for desired state, with a single writer
thread and all access off the event loop. k3s backs a Kubernetes API server
with SQLite, so it is ample here."* This module is that, plus the seam that
makes the second half of the sentence — swapping SQLite for PostgreSQL when
one appliance becomes several — a change to a URL rather than a rewrite.

**Why SQLAlchemy rather than the ``sqlite3`` driver.** Not for the ORM. For the
dialect boundary: the schema is declared once and emitted as SQLite DDL or
PostgreSQL DDL by the same code, and every query is written against the same
API. A direct driver would mean hand-written SQL that is portable only by
inspection, and the day the URL changed would be the day it was discovered not
to be. ``SPARK_PULSE_DATABASE_URL=postgresql+psycopg://...`` is the whole
migration path, and ``pip install spark-pulse[postgres]`` the whole
dependency.

**Why synchronous.** Everything in ``tools/`` is synchronous and runs on the
AnyIO worker threads FastAPI hands to sync endpoints; the async half of the
program is the agent transport and the auth routes. A synchronous engine
therefore matches the code that has the most state to store, and the async
callers reach it through ``run_in_threadpool`` — which is §3.3's "all access
off the event loop" stated as a rule rather than hoped for.

**Do not use ``Session.merge`` for an upsert.** It decides between UPDATE and
INSERT from a load it performs itself, and on PostgreSQL that produced
``StaleDataError: UPDATE statement on table 'blobs' expected to update 1
row(s); 0 were matched`` — it had chosen to update a row its own load had
seen, and the statement then matched nothing. SQLite never showed it. Write
the decision out instead::

    row = db.get(Model, key)
    if row is None:
        db.add(Model(...))
    else:
        row.field = value

which puts the choice inside the transaction, where it can be held.

**Portability is a constraint on the schema, not a promise about it.** Column
types here are the ones both backends have: ``String``, ``Integer``,
``Float``, ``Boolean``, ``Text``, and JSON via SQLAlchemy's dialect-neutral
``JSON``. Nothing here may use ``AUTOINCREMENT``, ``ON CONFLICT`` spelled for
one backend, or a SQLite-only pragma outside :func:`_configure_sqlite`.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from sqlalchemy import create_engine, event
from sqlalchemy import insert, select, text, update
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy import String, Text
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    sessionmaker,
)
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)

__all__ = [
    "Base",
    "configure",
    "database_url",
    "default_database_url",
    "dispose",
    "engine",
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "MigrationReentered",
    "MigrationsInvalid",
    "SchemaTooNew",
    "SchemaVersionInvalid",
    "is_done",
    "mark_done",
    "mark_done_within",
    "migrate",
    "schema_status",
    "session_scope",
]


class Base(DeclarativeBase):
    """The declarative base every table in this program inherits from."""


class Meta(Base):
    """Bookkeeping that has to outlive the rows it describes.

    A one-time import cannot key off "is the table empty" — deleting the last
    deployment would make it empty again and the import would run a second
    time, resurrecting everything the operator had removed. It keys off a row
    here instead, which no amount of deleting deployments touches.
    """

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    #: ``Text``: the enrolment ledger stores a full filesystem path here, and
    #: a declared length is one only PostgreSQL enforces — the exact shape of
    #: the bug that made the ledger's own key a hash instead of a path.
    value: Mapped[str] = mapped_column(Text, default="")


def mark_done(key: str, value: str = "1") -> bool:
    """Record that ``key`` has happened. False if it already had.

    Prefer :func:`mark_done_within` for a one-time import: this commits on its
    own, so a caller that marks here and writes rows afterwards has two
    transactions and a window between them.
    """
    with session_scope() as db:
        return mark_done_within(db, key, value)


def mark_done_within(db: Session, key: str, value: str = "1") -> bool:
    """Record ``key`` inside the caller's transaction. False if already done.

    This exists because the marker and the work it describes have to land
    together. A one-time import that commits "imported" first and then writes
    the rows has a window: die in it, and the marker says the file was taken
    while none of it was — permanently, because the marker is what stops it
    being tried again. The file is then silently discarded, which is the
    "empty cluster" every state module here refuses by name.

    ``IntegrityError`` on commit is the other instance racing us; the loser's
    whole transaction rolls back, marker and rows together, and the winner's
    import stands.
    """
    if db.get(Meta, key) is not None:
        return False
    db.add(Meta(key=key, value=value))
    return True


def is_done(key: str) -> bool:
    with session_scope() as db:
        return db.get(Meta, key) is not None


def default_database_url() -> str:
    """Where the database lives when nothing says otherwise.

    Beside the JSON files it replaces, so an operator looking for state finds
    it where they already look. Simulation gets its own file inside the
    package's gitignored ``data/`` directory, for the same reason the
    deployment records do: an e2e run must not be able to write over the
    deployments of the machine it runs on.
    """
    if os.environ.get("SIMULATION_MODE", "0") == "1":
        path = Path(__file__).resolve().parent / "data" / "spark-pulse.db"
    else:
        path = Path.home() / ".config" / "spark-pulse" / "spark-pulse.db"
    return f"sqlite:///{path}"


def database_url() -> str:
    """The configured URL, or the default."""
    from spark_pulse.config import config

    return (
        os.environ.get("SPARK_PULSE_DATABASE_URL")
        or config.database_url
        or (default_database_url())
    )


_lock = threading.Lock()
_engine: Engine | None = None
_sessionmaker: sessionmaker[Session] | None = None
_configured_url: str | None = None


def _is_sqlite(url: str) -> bool:
    return make_url(url).get_backend_name() == "sqlite"


def _is_memory(url: str) -> bool:
    database = make_url(url).database
    return _is_sqlite(url) and (not database or database == ":memory:")


def _configure_sqlite(engine: Engine) -> None:
    """The pragmas that make SQLite safe for more than one reader.

    WAL is the one that matters: without it a writer blocks every reader for
    the length of its transaction, and with it readers never block at all.
    ``busy_timeout`` covers the one case WAL does not — two writers — by
    waiting rather than failing, which at this scale means waiting for a
    login to finish.
    """

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()


def _create_engine(url: str, **engine_kwargs: Any) -> Engine:
    if _is_memory(url):
        # One shared connection, or every session gets its own empty database.
        return create_engine(
            url,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
            hide_parameters=True,
        )
    if _is_sqlite(url):
        path = Path(make_url(url).database or "")
        path.parent.mkdir(parents=True, exist_ok=True)
        # 0600 *before* the first connection, not after. Connecting runs
        # `PRAGMA journal_mode=WAL`, and SQLite copies the database file's mode
        # onto the `-wal` and `-shm` sidecars at the moment it creates them —
        # so a chmod afterwards secured the database and left the sidecars at
        # the umask default. Those sidecars hold the rows most recently
        # written, which on a first run is every session token this process has
        # ever minted. The exposure this comment claims to prevent was real for
        # exactly the run that matters most.
        try:
            path.touch(mode=0o600, exist_ok=True)
            path.chmod(0o600)
        except OSError:  # pragma: no cover — a filesystem without modes
            pass
        created = create_engine(
            url, connect_args={"check_same_thread": False}, hide_parameters=True
        )
        _configure_sqlite(created)
        with created.connect():
            pass
        for sidecar in (
            path.with_name(path.name + "-wal"),
            path.with_name(path.name + "-shm"),
        ):
            try:
                if sidecar.exists():
                    sidecar.chmod(0o600)
            except OSError:  # pragma: no cover
                pass
        return created
    return create_engine(url, pool_pre_ping=True, hide_parameters=True, **engine_kwargs)


#: Every module that declares a table. Imported before ``create_all`` so the
#: schema is the whole schema: SQLAlchemy only emits DDL for models it has
#: seen, so a process that happened not to import one would create a database
#: missing that table and fail on the first query against it — at runtime, on
#: whichever call site got there first.
_MODEL_MODULES = (
    "spark_pulse.sessions",
    "spark_pulse.oauth_store",
    "spark_pulse.mcp_tasks",
    "spark_pulse.blobs",
    "spark_pulse.tools.deployment_records",
    "spark_pulse.tools.event_log",
    "spark_pulse.tools.assistant_store",
    "spark_pulse.tools.node_events",
    "spark_pulse.tools.node_health",
    "spark_pulse.tools.doctor_history",
    "spark_pulse.tools.footprints",
    "spark_pulse.tools.metric_history",
    "spark_pulse.tools.node_registry",
    "spark_pulse.tools.benchmarking",
    "spark_pulse.tools.custom_recipes",
    "spark_pulse.tools.scheduled_deploys",
    "spark_pulse.tools.setting_trials",
    "spark_pulse.tools.leadership",
    "spark_pulse.agent.enrollment",
    "spark_pulse.agent.ca_store",
    "spark_pulse.config_store",
    "spark_pulse.agent.ssh_store",
    "spark_pulse.library_store",
    "spark_pulse.mcp_confirm",
)


def _load_models() -> None:
    import importlib

    for name in _MODEL_MODULES:
        # Importing ``spark_pulse.tools.benchmarking`` by name binds the *real*
        # module onto the ``spark_pulse.tools`` package, and in simulation that
        # attribute is the mock the switch chose. Loading a table must not undo
        # the switch: it once made every simulated control plane run the real
        # benchmark tool, which reported itself missing on CI and disabled the
        # launcher there while it worked on a machine that had it installed.
        # The package first, so its own ``__init__`` has made its choice
        # before the submodule import can overwrite it.
        package_name, _, attribute = name.rpartition(".")
        package = importlib.import_module(package_name)
        bound = getattr(package, attribute, None)
        try:
            importlib.import_module(name)
        except ModuleNotFoundError as exc:
            # A stripped install genuinely may not carry every module. Anything
            # else — an ImportError from a bad dependency, a SyntaxError — must
            # not be swallowed: the schema would then be emitted *without* that
            # table and the failure would surface much later as "no such table"
            # at whichever call site got there first, which is precisely what
            # importing them all up front exists to prevent.
            logger.warning(
                "no model module %s (%s); its table will be absent", name, exc
            )
        except Exception:
            logger.exception("model module %s failed to import", name)
            raise
        if bound is not None:
            setattr(package, attribute, bound)


def _tables_present(engine: Engine) -> bool:
    """True when any application table (``meta`` aside) exists: not brand new."""
    from sqlalchemy import inspect as sa_inspect

    existing = set(sa_inspect(engine).get_table_names())
    return any(n in existing for n in Base.metadata.tables if n != "meta")


def _create_schema(engine: Engine) -> None:
    """Create any missing table, tolerating another instance doing the same.

    ``create_all`` checks what exists and then creates what does not, and
    those are two steps. Two control planes starting against one PostgreSQL
    — which is the *ordinary* case once there is more than one instance, not
    a rare race — both see a table missing and both create it, and the loser
    gets ``duplicate key value violates unique constraint
    "pg_type_typname_nsp_index"``. Observed, not imagined: six agents sharing
    one database reproduced it immediately.

    The loser's answer is not to fail. It is to look again: if the table it
    was told it could not create now exists, the schema is what it needed to
    be and somebody else did the work.

    **The retry has to be a loop, not a second attempt.** Losing once says
    nothing about the next table: ``create_all`` emits one statement per
    table, so a starter that loses the race on ``blobs`` can re-inspect, still
    find ``scheduled_deploys`` missing, and lose that one too — to the very
    instance it was already racing. A single retry made that second loss fatal
    and it grew likelier with every table added; six starters and nine tables
    hit it about one run in eight, which is exactly the shape of flake that
    reads as "CI is unreliable" rather than as a bug.

    The loop ends when nothing is missing — the only condition that means the
    schema is ready — and the last attempt is deliberately unguarded so a real
    error (no permission, bad column type) reaches the caller as itself rather
    than as "gave up after N tries".
    """
    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError

    #: Enough that a starter losing a race on every table still finishes,
    #: bounded so a genuine failure cannot spin.
    attempts = len(Base.metadata.tables) + 1

    for remaining in range(attempts, 0, -1):
        try:
            Base.metadata.create_all(engine)
            return
        except (IntegrityError, ProgrammingError, DBAPIError):
            existing = set(sa_inspect(engine).get_table_names())
            if all(name in existing for name in Base.metadata.tables):
                return  # another instance created them while we were looking
            if remaining == 1:
                raise


#: The schema version this binary needs. Version 1 is the schema as ``create_all``
#: builds it; a later version adds a step to :data:`MIGRATIONS` and raises this.
SCHEMA_VERSION = 1

#: Additive steps keyed by the version each one produces: new tables, new
#: nullable columns, never a drop or a rewrite across a minor release.
#:
#: A step takes the open connection and runs in the same transaction that
#: stamps it. Two rules: it must be **idempotent** (``checkfirst=True`` /
#: ``IF NOT EXISTS`` for a table, because a step that makes a table the models
#: also declare is followed by ``create_all``, and a replica may have made it
#: already), and it may use **only the ``conn`` it is given** — never
#: ``session_scope()`` or ``engine()``, which would wait on the lock the
#: startup sequence holds. Re-entering raises :class:`MigrationReentered`.
MIGRATIONS: dict[int, Callable[[Connection], None]] = {}

_VERSION_KEY = "schema_version"


class SchemaTooNew(RuntimeError):
    """The database is at a schema version newer than this binary knows."""

    def __init__(self, stored: int, required: int) -> None:
        self.stored = stored
        self.required = required
        super().__init__(
            f"the database is at schema version {stored}, but this spark-pulse "
            f"only knows version {required}; upgrade spark-pulse rather than "
            "run it against a newer database"
        )


class SchemaVersionInvalid(RuntimeError):
    """``meta.schema_version`` holds something that is not an integer."""

    def __init__(self, value: str) -> None:
        self.value = value
        super().__init__(
            f"meta.schema_version holds {value!r}, which is not an integer; "
            "the database is damaged or was written by something else"
        )


class MigrationsInvalid(RuntimeError):
    """The shipped ``MIGRATIONS`` table does not match ``SCHEMA_VERSION``."""


class MigrationReentered(RuntimeError):
    """A migration step called back into the database layer."""


#: Consecutive lost races (another instance moved the version under a step)
#: tolerated before giving up. Successful steps do not count.
_MAX_LOST_RACES = 5

#: PostgreSQL advisory-lock keys: one held for the whole startup sequence, one
#: per step transaction. Distinct, so a step inside startup cannot wait on it.
_STARTUP_LOCK_KEY = 0x53504D49  # "SPMI"
_STEP_LOCK_KEY = 0x53504D4A

_state = threading.local()

#: A refusal that no retry can change (a newer or damaged database, a bad
#: ``MIGRATIONS`` table), kept with the URL it was for so the next call
#: re-raises it instead of re-running startup. ``configure()`` clears it.
_PERMANENT = (SchemaTooNew, SchemaVersionInvalid, MigrationsInvalid)
_refusal: tuple[str, BaseException] | None = None


def _fresh_copy(exc: BaseException) -> BaseException:
    """A new instance of a cached refusal, so tracebacks do not pile up on one."""
    if isinstance(exc, SchemaTooNew):
        return SchemaTooNew(exc.stored, exc.required)
    if isinstance(exc, SchemaVersionInvalid):
        return SchemaVersionInvalid(exc.value)
    return type(exc)(*exc.args)


def _refuse_reentry() -> None:
    if getattr(_state, "migrating", False):
        raise MigrationReentered(
            "a migration step called engine() or session_scope(); a step may "
            "use only the connection it was given"
        )


class _LostRace(Exception):
    """Another instance moved the stored version under this step."""


def _validate_migrations() -> None:
    expected = set(range(2, SCHEMA_VERSION + 1))
    if set(MIGRATIONS) != expected:
        raise MigrationsInvalid(
            f"MIGRATIONS has versions {sorted(MIGRATIONS)} but SCHEMA_VERSION "
            f"{SCHEMA_VERSION} needs exactly {sorted(expected)}"
        )


def _stored_version(conn: Connection) -> int | None:
    row = conn.execute(select(Meta.value).where(Meta.key == _VERSION_KEY)).first()
    if row is None:
        return None
    return _parse_version(row[0])


def _parse_version(raw: object) -> int:
    try:
        value = int(raw)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        raise SchemaVersionInvalid(str(raw)) from None
    if value < 1:
        raise SchemaVersionInvalid(str(raw))
    return value


def _peek_version(engine: Engine) -> int | None:
    """The stored version, or None when there is no ``meta`` table or no row yet."""
    from sqlalchemy import inspect as sa_inspect

    if "meta" not in sa_inspect(engine).get_table_names():
        return None
    with engine.connect() as conn:
        return _stored_version(conn)


def _first_stamp(engine: Engine, version: int) -> None:
    """Write the first version row; losing the insert to another instance is fine."""
    from sqlalchemy.exc import IntegrityError

    try:
        with engine.begin() as conn:
            if _stored_version(conn) is None:
                conn.execute(insert(Meta).values(key=_VERSION_KEY, value=str(version)))
    except IntegrityError:
        pass  # another instance stamped first


@contextmanager
def _startup_lock(engine: Engine) -> Iterator[None]:
    """One lock around the whole startup (and ``migrate()``), whoever else is starting.

    PostgreSQL: a session-level advisory lock, so replicas starting together
    are serialised and a fresh database is created and stamped by one of them.
    File-based SQLite: an exclusive ``flock`` on ``<db>.startup.lock`` beside
    the database, because several *processes* (a service and a CLI, two
    workers) can share the file even though one process is serialised by
    ``_lock``. In-memory SQLite is one process and needs nothing.
    """
    if engine.dialect.name == "postgresql":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": _STARTUP_LOCK_KEY})
            try:
                yield
            finally:
                try:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:k)"),
                        {"k": _STARTUP_LOCK_KEY},
                    )
                except Exception:
                    # Never replace the caller's error with the unlock's. A
                    # connection that could not unlock is dropped, which
                    # releases a session-level lock on the server's side.
                    logger.exception("could not release the startup lock")
                    conn.invalidate()
        return
    path = engine.url.database if engine.dialect.name == "sqlite" else None
    if not path or path == ":memory:":
        yield
        return
    try:
        import fcntl
    except ImportError:  # pragma: no cover — not POSIX
        fcntl = None  # type: ignore[assignment]
    lock_path = path + ".startup.lock"
    fd = None
    try:
        if fcntl is None:
            raise OSError("no flock on this platform")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError as exc:
        # A read-only directory, ENOLCK on a network filesystem: slower to
        # reason about, not a reason to refuse to start.
        logger.warning(
            "could not take the startup lock %s (%s); continuing without "
            "serialising against other processes",
            lock_path,
            exc,
        )
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)  # closing the descriptor drops the lock


@contextmanager
def _step_transaction(engine: Engine) -> Iterator[Connection]:
    """One migration step's transaction, on a connection of its own.

    PostgreSQL: an ordinary transaction holding an advisory lock. SQLite:
    pysqlite opens no transaction before DDL, so this connection runs in
    autocommit mode and issues ``BEGIN IMMEDIATE`` itself, which takes the
    write lock up front (a deferred BEGIN that reads and then writes can be
    refused at once, ``busy_timeout`` notwithstanding) and keeps the step's
    DDL and its stamp in one transaction. Only this path does it; the
    application's own sessions are left in pysqlite's default mode.
    """
    if engine.dialect.name != "sqlite":
        with engine.connect() as conn, conn.begin():
            if conn.dialect.name == "postgresql":
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:k)"), {"k": _STEP_LOCK_KEY}
                )
            yield conn
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.exec_driver_sql("COMMIT")
        except BaseException:
            # Roll back, but never let a failing ROLLBACK replace the error
            # that got us here.
            raw = conn.connection.dbapi_connection
            if getattr(raw, "in_transaction", True):
                try:
                    conn.exec_driver_sql("ROLLBACK")
                except Exception:  # pragma: no cover
                    logger.exception("rollback of a failed migration step failed")
            raise


@contextmanager
def write_transaction() -> Iterator[Connection]:
    """One transaction with writers kept out, on a connection of its own.

    SQLite takes the write lock up front (``BEGIN IMMEDIATE``), so it works
    whatever a caller's session has already read; PostgreSQL holds an advisory
    lock. Bind a ``Session`` to it with ``join_transaction_mode="rollback_only"``
    and ``flush()``: this context commits, or rolls back on an error.

    The caller must hold no uncommitted writes of its own: a ``session_scope()``
    that has written and is still open holds SQLite's write lock (and on
    PostgreSQL the row locks), so this connection waits out ``busy_timeout``
    and fails with ``database is locked``. Commit first, or do the writes here.
    Reads are fine. A ``session_scope()`` opened *inside* this one is the same
    mistake the other way round: write through the bound session instead.
    """
    with _step_transaction(engine()) as conn:
        yield conn


def _run_steps(engine: Engine) -> int:
    """Apply the steps above the stored version, in order, once each.

    Each step runs in its own transaction with its stamp, which only lands if
    the stored version is still the one the step started from (a lost race
    rolls the step back and re-reads). Only lost races count against
    :data:`_MAX_LOST_RACES`; a long upgrade is not a failure.
    """
    _validate_migrations()
    lost = 0
    while True:
        with engine.connect() as conn:
            stored = _stored_version(conn)
        if stored is None:
            # Never stamped: a database from before versioning is baseline 1,
            # the same reading startup gives it.
            _first_stamp(engine, 1)
            continue
        if stored > SCHEMA_VERSION:
            raise SchemaTooNew(stored, SCHEMA_VERSION)
        if stored == SCHEMA_VERSION:
            return stored
        try:
            with _step_transaction(engine) as conn:
                if _stored_version(conn) != stored:
                    raise _LostRace
                _state.migrating = True
                try:
                    MIGRATIONS[stored + 1](conn)
                finally:
                    _state.migrating = False
                moved = conn.execute(
                    update(Meta)
                    .where(Meta.key == _VERSION_KEY, Meta.value == str(stored))
                    .values(value=str(stored + 1))
                )
                if moved.rowcount == 0:
                    raise _LostRace
            lost = 0
        except _LostRace:
            lost += 1
            if lost >= _MAX_LOST_RACES:
                raise RuntimeError(
                    f"could not migrate the database: lost the race {lost} times"
                ) from None


def _migration_deferred() -> bool:
    """Whether this process leaves migrating to the lease holder (HA mode)."""
    from spark_pulse import cluster

    return cluster.ha_mode()


def _startup(engine: Engine) -> None:
    """The one startup sequence: check, create or migrate, then the safety net.

    1. A newer or corrupt stored version is refused before any DDL.
    2. A database with no application tables is new: create the schema and
       stamp it current, together, under the startup lock.
    3. An existing one is stamped 1 if it never was, then its steps run
       *first*, and ``create_all`` last, as a net that creates nothing a step
       already made.
    """
    _validate_migrations()
    with _startup_lock(engine):
        stored = _peek_version(engine)
        if stored is not None and stored > SCHEMA_VERSION:
            raise SchemaTooNew(stored, SCHEMA_VERSION)
        if stored is None and not _tables_present(engine):
            _create_schema(engine)
            _first_stamp(engine, SCHEMA_VERSION)
            return
        if stored is not None and stored < SCHEMA_VERSION and _migration_deferred():
            # HA: only the lease holder migrates (#284), on acquiring. A
            # replica on newer code than the database waits for it.
            logger.info(
                "database schema is version %s, this build needs %s; the "
                "leader migrates it",
                stored,
                SCHEMA_VERSION,
            )
            # Missing tables are not a migration: the lease itself lives in one,
            # and it must exist before the first replica can be elected leader.
            _create_schema(engine)
            return
        if stored is None:
            Meta.__table__.create(engine, checkfirst=True)
            _first_stamp(engine, 1)
        _run_steps(engine)
        _create_schema(engine)


def migrate() -> int:
    """Apply every migration above the stored version, in order, once each.

    Idempotent. Returns the version the database ends at; a database with no
    version row is baseline 1. Single-replica mode runs this when the engine
    is built; in HA the lease holder calls it. ``_lock`` is held throughout, as
    it is at startup, so ``configure()`` cannot dispose the engine mid-step; a
    step that calls back into :func:`engine` is refused before it waits.
    """
    eng = engine()
    with _lock:
        if _engine is not eng:  # reconfigured between the two lines
            raise RuntimeError("the database was reconfigured during migrate()")
        with _startup_lock(eng):
            return _run_steps(eng)


def _peek_sqlite_file(path: str) -> int | None:
    """Read the version from a SQLite file strictly read-only; None if absent."""
    import sqlite3
    from urllib.parse import quote

    if not os.path.exists(path):
        return None
    # A read-only connection to a WAL database creates ``-wal``/``-shm`` when
    # there are none. With neither present every committed page is in the main
    # file (no writer has the database open), so read it ``immutable`` and
    # leave nothing behind; with them present, someone has it open and the
    # ordinary read-only open creates nothing.
    quiet = not any(os.path.exists(path + suffix) for suffix in ("-wal", "-shm"))
    mode = "mode=ro&immutable=1" if quiet else "mode=ro"
    raw = sqlite3.connect(f"file:{quote(path)}?{mode}", uri=True)
    try:
        has_meta = raw.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if not has_meta:
            return None
        row = raw.execute(
            "SELECT value FROM meta WHERE key=?", (_VERSION_KEY,)
        ).fetchone()
        return None if row is None else _parse_version(row[0])
    finally:
        raw.close()


def schema_status() -> tuple[int | None, int]:
    """``(stored, required)``: the database's version (None if unstamped) and ours.

    Read-only: it never creates, stamps or migrates anything, and reports a
    too-new database as it is rather than refusing. A file-based SQLite
    database that does not exist is left uncreated, and one that does is
    opened ``mode=ro``. A corrupt version raises :class:`SchemaVersionInvalid`.
    """
    with _lock:
        live, live_url = _engine, _configured_url
    url = database_url()
    if live is not None and live_url == url:
        return _peek_version(live), SCHEMA_VERSION
    if _is_sqlite(url):
        if _is_memory(url):
            return None, SCHEMA_VERSION
        return _peek_sqlite_file(make_url(url).database or ""), SCHEMA_VERSION
    probe = _create_engine(url)
    try:
        return _peek_version(probe), SCHEMA_VERSION
    finally:
        probe.dispose()


def _session_factory() -> "sessionmaker[Session]":
    """The session factory, built if needed, read under the lock that builds it."""
    _refuse_reentry()
    engine()
    with _lock:
        if _sessionmaker is None:  # pragma: no cover — configure() raced us
            raise RuntimeError("the database was reconfigured mid-transaction")
        return _sessionmaker


def engine() -> Engine:
    """The process-wide engine, built on first use and reused after."""
    global _engine, _sessionmaker, _configured_url, _refusal
    _refuse_reentry()
    url = database_url()
    with _lock:
        if _refusal is not None and _refusal[0] == url:
            raise _fresh_copy(_refusal[1]) from None
        if _engine is None or _configured_url != url:
            if _engine is not None:
                _engine.dispose()
            _engine = _create_engine(url)
            _sessionmaker = sessionmaker(bind=_engine, expire_on_commit=False)
            _configured_url = url
            try:
                _load_models()
                _startup(_engine)
            except BaseException as exc:
                # Do not leave a half-checked engine behind: the next call must
                # check the schema again rather than trust it.
                _engine.dispose()
                _engine = _sessionmaker = _configured_url = None
                if isinstance(exc, _PERMANENT):
                    _refusal = (url, exc)
                    logger.error("refusing to start on this database: %s", exc)
                raise
        return _engine


def configure(url: str | None) -> None:
    """Point the process at ``url``, disposing whatever it held before.

    Tests use this to get a database per test; nothing in the product calls
    it, because the product reads the URL from configuration.
    """
    global _engine, _sessionmaker, _configured_url, _refusal
    with _lock:
        _refusal = None
        if _engine is not None:
            _engine.dispose()
        _engine = None
        _sessionmaker = None
        _configured_url = None
    if url is not None:
        os.environ["SPARK_PULSE_DATABASE_URL"] = url
    else:
        os.environ.pop("SPARK_PULSE_DATABASE_URL", None)


def dispose() -> None:
    """Close every pooled connection. Shutdown, and tests."""
    configure(os.environ.get("SPARK_PULSE_DATABASE_URL"))


@contextmanager
def session_scope() -> Iterator[Session]:
    """A transaction: commits on success, rolls back on anything else.

    Every write goes through here rather than through a bare session, so
    "half the change landed" is not a state this program can reach — which is
    the whole reason the JSON files were written atomically, expressed once
    instead of at each call site.
    """
    # The factory is captured under the same lock that builds it. Reading the
    # global afterwards left a window in which ``configure()`` could null it,
    # and the guard was an ``assert`` — stripped under ``python -O``, where it
    # becomes ``TypeError: 'NoneType' object is not callable``.
    factory = _session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
