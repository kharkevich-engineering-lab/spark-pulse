"""The state store, and the seam that makes the backend replaceable.

``docs/design/cluster-agent-plan.md`` §3.3 chose SQLite in WAL mode. The reason this
goes through SQLAlchemy rather than the ``sqlite3`` driver is the second half
of that decision — that one appliance becoming several is a change to a URL —
and a claim like that is worth a test rather than a comment.

:func:`test_every_table_emits_postgresql_ddl` is that test. It compiles the
schema for the PostgreSQL dialect without a PostgreSQL server, so a column
type that only SQLite has fails here rather than on the day somebody sets
``SPARK_PULSE_DATABASE_URL``. It cannot prove the queries behave identically —
only a real server does that — and it does prove the schema is portable, which
is the half that is cheap to get wrong and expensive to discover.
"""

from __future__ import annotations

import os
import sqlite3
import time

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from spark_pulse import db, sessions

# ── The engine ──────────────────────────────────────────────────────────────


def test_the_sqlite_file_is_not_world_readable(tmp_path):
    """The rows hold OIDC access and refresh tokens.

    In memory those were unreachable by other users on the machine; in a file
    at the default 0644 they are readable by every one of them.
    """
    path = tmp_path / "state.db"
    db.configure(f"sqlite:///{path}")
    sessions.create(user={"sub": "alice"}, expires_at=time.time() + 60)

    assert path.exists()
    assert path.stat().st_mode & 0o077 == 0


def test_sqlite_runs_in_wal_mode(tmp_path):
    """§3.3 says WAL, and the reason is readers.

    Without it a writer blocks every reader for the length of its
    transaction; with it readers never block at all — which is what makes one
    file safe for the several worker processes this exists to allow.
    """
    path = tmp_path / "state.db"
    db.configure(f"sqlite:///{path}")
    sessions.create(user={"sub": "alice"}, expires_at=time.time() + 60)

    with sqlite3.connect(path) as raw:
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_the_engine_is_rebuilt_when_the_url_changes(tmp_path):
    """Two databases, and nothing leaks between them."""
    first, second = tmp_path / "one.db", tmp_path / "two.db"

    db.configure(f"sqlite:///{first}")
    token = sessions.create(user={"sub": "alice"}, expires_at=time.time() + 60)
    assert sessions.get(token) is not None

    db.configure(f"sqlite:///{second}")
    assert sessions.get(token) is None, "a different database answered for the first"

    db.configure(f"sqlite:///{first}")
    assert sessions.get(token) is not None, "the first database lost its row"


def test_a_failed_write_leaves_nothing_behind(tmp_path):
    """``session_scope`` rolls back, so half a change is not a state to reach."""
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    before = sessions.count()

    with pytest.raises(RuntimeError):
        with db.session_scope() as active:
            active.add(sessions.Session(token="doomed", expires_at=0.0, user={}))
            raise RuntimeError("something went wrong mid-transaction")

    assert sessions.count() == before
    assert sessions.get("doomed") is None


# ── Portability ─────────────────────────────────────────────────────────────


def test_every_table_emits_postgresql_ddl():
    """The scale case, checked without a PostgreSQL server.

    Compiling the schema for the PostgreSQL dialect catches the thing that
    actually breaks a backend swap: a column type, default or constraint that
    only one backend has. It is not a promise that every query behaves
    identically — that needs a real server — but it is the half that would
    otherwise be discovered by an operator rather than by us.
    """
    dialect = postgresql.dialect()

    for table in db.Base.metadata.sorted_tables:
        statement = str(CreateTable(table).compile(dialect=dialect))
        assert f"CREATE TABLE {table.name}" in statement.replace('"', "")
        # The spellings SQLite tolerates and PostgreSQL does not.
        assert "AUTOINCREMENT" not in statement.upper()
        assert "DATETIME" not in statement.upper()


def test_the_event_log_is_part_of_the_portable_schema():
    """The newest table, named rather than left to the sweep above.

    It is the one whose ordering column had to be chosen for both backends:
    an insertion sequence rather than a timestamp, and epoch seconds rather
    than a ``DATETIME`` SQLite would have accepted and PostgreSQL would not.
    """
    from spark_pulse.tools import event_log  # noqa: F401 — registers the table

    table = db.Base.metadata.tables["deployment_events"]
    statement = str(CreateTable(table).compile(dialect=postgresql.dialect()))

    assert "DATETIME" not in statement.upper()
    assert "AUTOINCREMENT" not in statement.upper()
    assert {"resource", "recorded_at", "event_id", "seq"} <= set(table.columns.keys())
    assert any(
        [column.name for column in index.columns] == ["resource", "recorded_at"]
        for index in table.indexes
    ), "a run's history is read by resource and time, so that is the index"


def test_the_doctor_history_is_part_of_the_portable_schema():
    from spark_pulse.tools import doctor_history  # noqa: F401 — registers the table

    table = db.Base.metadata.tables["doctor_events"]
    statement = str(CreateTable(table).compile(dialect=postgresql.dialect()))

    assert "DATETIME" not in statement.upper()
    assert "AUTOINCREMENT" not in statement.upper()
    assert any(
        [column.name for column in index.columns] == ["node_id", "recorded_at"]
        for index in table.indexes
    ), "a node's history is read by node and time, so that is the index"


def test_the_schema_is_created_on_first_use(tmp_path):
    """No migration step to forget, and no empty-database failure mode."""
    path = tmp_path / "fresh.db"
    db.configure(f"sqlite:///{path}")

    assert sessions.count() == 0  # touching it is enough

    with sqlite3.connect(path) as raw:
        tables = {
            row[0]
            for row in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "sessions" in tables


# ── Sessions ────────────────────────────────────────────────────────────────


def test_a_session_round_trips(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    token = sessions.create(
        access_token="at",
        refresh_token="rt",
        expires_at=time.time() + 3600,
        user={"sub": "alice", "email": "alice@example.com"},
        created_at="2026-09-06T00:00:00+00:00",
    )

    stored = sessions.get(token)

    assert stored is not None
    assert stored["access_token"] == "at"
    assert stored["refresh_token"] == "rt"
    assert stored["user"]["sub"] == "alice"
    assert stored["created_at"] == "2026-09-06T00:00:00+00:00"


def test_a_minted_id_is_not_guessable(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")

    ids = {sessions.create(expires_at=time.time() + 60) for _ in range(50)}

    assert len(ids) == 50
    assert all(len(i) >= 32 for i in ids)


def test_an_expired_session_is_dropped_as_it_is_read(tmp_path):
    """What keeps the table bounded without a scheduled job.

    The busiest thing in the system reads sessions, so the busiest thing in
    the system is what cleans them.
    """
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    token = sessions.create(expires_at=time.time() - 1)

    assert sessions.get(token) is None
    assert sessions.count() == 0


def test_a_session_with_no_expiry_recorded_survives(tmp_path):
    """Rows written before expiry was tracked must not all die at once."""
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    token = sessions.create(expires_at=0.0, user={"sub": "alice"})

    assert sessions.get(token) is not None


def test_removing_a_session_is_idempotent(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    token = sessions.create(expires_at=time.time() + 60)

    assert sessions.remove(token) is True
    assert sessions.remove(token) is False
    assert sessions.remove("") is False


def test_sweeping_takes_the_expired_and_leaves_the_rest(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'state.db'}")
    live = sessions.create(expires_at=time.time() + 3600)
    sessions.create(expires_at=time.time() - 1)
    sessions.create(expires_at=time.time() - 500)
    forever = sessions.create(expires_at=0.0)

    assert sessions.sweep() == 2

    assert sessions.get(live) is not None
    assert sessions.get(forever) is not None, "no expiry recorded is not expired"
    assert sessions.count() == 2


def test_a_session_survives_a_restart(tmp_path):
    """The whole point of leaving the dictionary behind.

    Disposing the engine and building a new one against the same file is what
    a process restart is, from the database's side.
    """
    path = tmp_path / "state.db"
    db.configure(f"sqlite:///{path}")
    token = sessions.create(user={"sub": "alice"}, expires_at=time.time() + 3600)

    db.dispose()
    db.configure(f"sqlite:///{path}")

    assert sessions.get(token) is not None, "the session did not survive a restart"


def test_two_engines_on_one_file_see_each_others_writes(tmp_path):
    """The multi-worker case, which is why a shared store exists at all.

    Two engines against one file stand in for two uvicorn workers: a session
    minted by one has to be readable by the other, which is exactly what the
    in-memory dictionary could not do.
    """
    path = tmp_path / "state.db"
    db.configure(f"sqlite:///{path}")
    token = sessions.create(user={"sub": "alice"}, expires_at=time.time() + 3600)

    db.dispose()  # the second "worker" builds its own engine
    db.configure(f"sqlite:///{path}")

    assert sessions.get(token) is not None


# ── The one-time import ─────────────────────────────────────────────────────


class TestTheLegacyImportRunsOnce:
    """A JSON file is imported once, and "once" cannot mean "whenever empty".

    Keying the import off an empty table is the obvious implementation and is
    wrong in a way that only shows up later: deleting the last deployment
    empties the table, so the next read re-imports the file and resurrects
    every deployment the operator had removed. It is the same shape as the
    zombie record fixed in #40, arriving by a different route.
    """

    def _seed(self, path, records):
        import json

        path.write_text(json.dumps(records))

    def test_records_are_imported_from_the_legacy_file(self, tmp_path, monkeypatch):
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)

        assert [r["id"] for r in store.load()] == ["dep-1"]

    def test_deleting_the_last_record_does_not_resurrect_the_file(
        self, tmp_path, monkeypatch
    ):
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)
        assert len(store.load()) == 1

        assert store.delete("dep-1") is True

        assert store.load() == [], "the legacy file was imported a second time"
        assert legacy.exists(), "the operator's file is left where it was"

    def test_saving_an_empty_set_stays_empty(self, tmp_path, monkeypatch):
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)
        store.load()

        store.save([])

        assert store.load() == []

    def test_a_per_row_write_imports_the_legacy_file_before_it_writes(
        self, tmp_path, monkeypatch
    ):
        """The import is keyed on ``meta``, not on which call happened first.

        ``upsert`` can be the first thing a process does — a deploy that starts
        before anything has listed. If it skipped the import, its row would be
        the only row, and the operator's existing deployments would arrive on
        whichever later call did remember, over the top of it.
        """
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)

        store.upsert({"id": "dep-2", "status": "pending", "runtime": "native"})

        assert {r["id"] for r in store.load()} == {"dep-1", "dep-2"}

    def test_a_per_row_delete_of_the_last_record_does_not_resurrect_the_file(
        self, tmp_path, monkeypatch
    ):
        """The same guarantee ``delete`` has, through the batched form."""
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)

        assert store.delete_many(["dep-1"]) == 1

        assert store.load() == [], "the legacy file was imported a second time"

    def test_a_file_restored_after_a_fresh_start_is_still_imported(
        self, tmp_path, monkeypatch
    ):
        """A fresh install must not record an import it never performed."""
        from spark_pulse.tools import deployment_records as store

        db.configure(f"sqlite:///{tmp_path / 'state.db'}")
        legacy = tmp_path / "deployments.json"
        monkeypatch.setattr(store, "RECORDS_FILE", legacy)
        assert store.load() == []  # nothing to import yet

        self._seed(legacy, [{"id": "dep-1", "status": "running", "runtime": "native"}])

        assert [r["id"] for r in store.load()] == ["dep-1"]


def test_concurrent_schema_creation_does_not_fail(tmp_path):
    """Two control planes starting at once must both come up.

    ``create_all`` checks what exists and then creates what does not, and
    those are two steps. Once there is more than one instance against one
    database that is the *ordinary* startup, not a rare race — both see a
    table missing, both create it, and the loser gets a duplicate-object
    error from the server. Six agents sharing one PostgreSQL reproduced it
    immediately while this branch was being written.

    The loser's answer is to look again, not to fail.

    **Started on a barrier, and repeated.** Six threads merely *launched*
    together mostly do not collide — the first one through finishes the whole
    schema while the rest are still starting, so the race the test is named
    for never happens. Left that way it caught the original bug about one run
    in eight, which is not a guard but a coin that lands green often enough to
    look like a pass. The barrier holds every thread until all six are ready
    so they enter ``create_all`` at once, and the rounds repeat because even
    then the interleaving is the operating system's to choose.

    It is still a probability, not a proof — measured at roughly half of runs
    catching the single-retry bug, against one run in eight without the
    barrier. :func:`test_the_retry_is_a_loop_not_one_more_attempt` is the
    deterministic half; this one is the backstop that exercises real threads
    against a real file.
    """
    import threading

    from sqlalchemy import create_engine

    db._load_models()
    failures: list[Exception] = []
    rounds = 8
    starters = 6

    def build(url: str, gate: threading.Barrier) -> None:
        try:
            engine = create_engine(url)
            gate.wait()
            db._create_schema(engine)
            engine.dispose()
        except Exception as exc:  # noqa: BLE001 — the point is to catch any
            failures.append(exc)

    for round_number in range(rounds):
        # A new file each round: the race only exists while tables are
        # missing, so reusing one database would test an empty no-op after
        # the first pass.
        url = f"sqlite:///{tmp_path / f'race-{round_number}.db'}"
        gate = threading.Barrier(starters)
        threads = [
            threading.Thread(target=build, args=(url, gate)) for _ in range(starters)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert failures == []


def test_the_retry_is_a_loop_not_one_more_attempt(tmp_path, monkeypatch):
    """Losing one race says nothing about the next table.

    ``create_all`` emits one statement per table, so a starter that loses on
    ``blobs``, re-inspects, and finds ``scheduled_deploys`` still missing can
    lose that one too — to the very instance it was already racing. The
    original code retried exactly once, which made that second loss fatal, and
    it grew likelier with every table added.

    Driven here rather than raced: ``create_all`` is made to fail twice before
    succeeding, which is the case a single retry cannot survive and which no
    amount of thread scheduling makes certain.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError

    db._load_models()
    engine = create_engine(f"sqlite:///{tmp_path / 'retry.db'}")
    real_create_all = db.Base.metadata.create_all
    attempts = {"n": 0}

    def flaky(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise OperationalError(
                "CREATE TABLE scheduled_deploys",
                {},
                Exception("table scheduled_deploys already exists"),
            )
        return real_create_all(*args, **kwargs)

    monkeypatch.setattr(db.Base.metadata, "create_all", flaky)

    db._create_schema(engine)  # must not raise

    assert attempts["n"] == 3, "gave up before the schema was actually created"


def test_a_real_error_still_reaches_the_caller(tmp_path, monkeypatch):
    """The loop must not turn a genuine failure into a silent give-up.

    No permission, a bad column type: those never resolve however many times
    they are retried, and the caller has to see the error itself rather than a
    database that quietly has no tables.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError

    db._load_models()
    engine = create_engine(f"sqlite:///{tmp_path / 'broken.db'}")

    def always_fails(*_args, **_kwargs):
        raise OperationalError("CREATE TABLE x", {}, Exception("permission denied"))

    monkeypatch.setattr(db.Base.metadata, "create_all", always_fails)

    with pytest.raises(OperationalError, match="permission denied"):
        db._create_schema(engine)


def test_schema_creation_is_idempotent(tmp_path):
    """Called twice against the same database, the second is a no-op."""
    db.configure(f"sqlite:///{tmp_path / 'twice.db'}")
    engine = db.engine()

    db._create_schema(engine)
    db._create_schema(engine)

    assert sessions.count() == 0


def test_the_wal_sidecars_are_not_world_readable(tmp_path):
    """The `-wal` file holds the rows most recently written.

    SQLite copies the database file's mode onto the `-wal` and `-shm`
    sidecars at the moment it creates them, and connecting is what creates
    them. Chmodding the database *after* the first connection therefore
    secured the database and left the sidecars at the umask default — on a
    first run, containing every session token the process had just minted.
    """
    path = tmp_path / "state.db"
    db.configure(f"sqlite:///{path}")
    sessions.create(user={"sub": "alice"}, expires_at=time.time() + 60)

    wal = path.with_name(path.name + "-wal")
    assert wal.exists(), "WAL mode should have produced a -wal sidecar"
    for created in (path, wal):
        assert (
            created.stat().st_mode & 0o077 == 0
        ), f"{created.name} is readable by others"


def test_a_model_module_that_cannot_import_is_not_swallowed(monkeypatch):
    """Hiding it emits a schema without that table, and the failure then
    surfaces as "no such table" at whichever call site got there first —
    which is what importing them all up front exists to prevent."""
    import importlib

    real = importlib.import_module

    def explode(name, *args, **kwargs):
        if name == "spark_pulse.sessions":
            raise ImportError("a dependency of this module is broken")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", explode)

    with pytest.raises(ImportError):
        db._load_models()


def test_loading_the_tables_keeps_the_simulation_switch(monkeypatch):
    """Registering a table imports its module by name, which binds the real
    module onto ``spark_pulse.tools`` — over the mock the switch chose. That
    made every simulated control plane run the real benchmark tool."""
    import spark_pulse.mock.benchmarking as simulated
    from spark_pulse import db, tools

    monkeypatch.setattr(tools, "benchmarking", simulated)
    db._load_models()
    assert tools.benchmarking is simulated


def _status():
    """Start the engine (which stamps and migrates), then read the status."""
    db.engine()
    return db.schema_status()


def _version(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    return _status()


def test_a_fresh_database_is_stamped_current(tmp_path):
    assert _version(tmp_path) == (db.SCHEMA_VERSION, db.SCHEMA_VERSION)


def test_an_existing_unversioned_database_is_stamped_without_touching_tables(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.add(db.Meta(key="keep", value="1"))
        s.query(db.Meta).filter_by(key="schema_version").delete()
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    assert _status() == (db.SCHEMA_VERSION, db.SCHEMA_VERSION)
    assert db.is_done("keep")


def test_a_newer_database_is_refused_naming_both_versions(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = str(db.SCHEMA_VERSION + 4)
    with pytest.raises(db.SchemaTooNew) as exc:
        db.configure(f"sqlite:///{tmp_path / 'v.db'}")
        db.engine()
    assert str(db.SCHEMA_VERSION + 4) in str(exc.value)
    assert str(db.SCHEMA_VERSION) in str(exc.value)


def test_migrate_applies_each_step_once_in_order(tmp_path, monkeypatch):
    _version(tmp_path)
    calls = []
    base = db.SCHEMA_VERSION
    monkeypatch.setattr(db, "SCHEMA_VERSION", base + 2)
    monkeypatch.setattr(
        db,
        "MIGRATIONS",
        {base + 1: lambda c: calls.append("a"), base + 2: lambda c: calls.append("b")},
    )
    assert db.migrate() == base + 2
    assert db.migrate() == base + 2
    assert calls == ["a", "b"]
    assert _status()[0] == base + 2


def test_a_failing_step_is_not_stamped(tmp_path, monkeypatch):
    stored, required = _version(tmp_path)

    def boom(conn):
        raise ValueError("x")

    monkeypatch.setattr(db, "SCHEMA_VERSION", required + 1)
    monkeypatch.setattr(db, "MIGRATIONS", {required + 1: boom})
    with pytest.raises(ValueError):
        db.migrate()
    assert _status()[0] == stored


def _unversion(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.query(db.Meta).filter_by(key="schema_version").delete()
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")


def test_an_unversioned_existing_schema_runs_pending_steps(tmp_path, monkeypatch):
    _unversion(tmp_path)
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda c: calls.append(2)})
    assert _status() == (2, 2)
    assert calls == [2]


def test_a_fresh_database_skips_steps_when_stamped_current(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda c: calls.append(2)})
    db.configure(f"sqlite:///{tmp_path / 'f.db'}")
    assert _status() == (2, 2)
    assert calls == []


def test_a_corrupt_version_raises_a_clear_error(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = "banana"
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    with pytest.raises(db.SchemaVersionInvalid, match="banana"):
        db.engine()


def test_a_missing_step_is_refused(monkeypatch):
    monkeypatch.setattr(db, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(db, "MIGRATIONS", {3: lambda c: None})
    with pytest.raises(db.MigrationsInvalid):
        db._validate_migrations()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda c: None, 3: lambda c: None})
    with pytest.raises(db.MigrationsInvalid):
        db._validate_migrations()


def test_the_shipped_migrations_are_valid():
    db._validate_migrations()


def test_a_lost_race_does_not_double_apply(tmp_path, monkeypatch):
    _version(tmp_path)
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda c: calls.append(1)})
    # another instance has already moved the database to 2
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = "2"
    real = db._stored_version
    reads = []

    def stale_first(conn):
        reads.append(1)
        return 1 if len(reads) == 1 else real(conn)

    monkeypatch.setattr(db, "_stored_version", stale_first)
    assert db._run_steps(db.engine()) == 2
    assert calls == []


def test_a_guarded_stamp_that_matches_nothing_rolls_the_step_back(
    tmp_path, monkeypatch
):
    _version(tmp_path)
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)

    def step(conn):
        calls.append(1)
        conn.execute(
            db.update(db.Meta).where(db.Meta.key == "schema_version").values(value="7")
        )

    monkeypatch.setattr(db, "MIGRATIONS", {2: step})
    with pytest.raises(RuntimeError, match="lost the race"):
        db.migrate()
    assert len(calls) == db._MAX_LOST_RACES
    assert _status()[0] == 1


def test_a_failing_step_rolls_back_its_ddl_on_sqlite(tmp_path, monkeypatch):
    _version(tmp_path)

    def step(conn):
        conn.exec_driver_sql("CREATE TABLE half_done (id INTEGER)")
        raise ValueError("after the DDL")

    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: step})
    with pytest.raises(ValueError):
        db.migrate()
    from sqlalchemy import inspect

    assert "half_done" not in inspect(db.engine()).get_table_names()
    assert _status()[0] == 1


def test_a_failed_start_resets_the_engine_so_the_next_call_checks_again(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = "99"
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    for _ in range(2):
        with pytest.raises(db.SchemaTooNew):
            db.engine()
    assert db._engine is None


def test_a_long_upgrade_is_not_a_lost_race(tmp_path, monkeypatch):
    _unversion(tmp_path)
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 7)
    monkeypatch.setattr(
        db, "MIGRATIONS", {v: (lambda c, v=v: calls.append(v)) for v in range(2, 8)}
    )
    assert _status() == (7, 7)
    assert calls == [2, 3, 4, 5, 6, 7]


def test_a_step_may_make_a_table_the_models_declare(tmp_path, monkeypatch):
    _unversion(tmp_path)
    table = db.Base.metadata.tables["blobs"]
    with db.session_scope() as s:
        s.connection().exec_driver_sql("DROP TABLE blobs")
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(
        db, "MIGRATIONS", {2: lambda c: table.create(c, checkfirst=True)}
    )
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    assert _status() == (2, 2)
    from sqlalchemy import inspect

    assert "blobs" in inspect(db.engine()).get_table_names()


def test_a_newer_database_is_refused_before_any_ddl(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.connection().exec_driver_sql("DROP TABLE blobs")
        s.get(db.Meta, "schema_version").value = str(db.SCHEMA_VERSION + 1)
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    with pytest.raises(db.SchemaTooNew):
        db.engine()
    import sqlite3

    names = {
        r[0]
        for r in sqlite3.connect(tmp_path / "v.db").execute(
            "SELECT name FROM sqlite_master"
        )
    }
    assert "blobs" not in names


def test_a_step_that_ends_its_own_transaction_does_not_hide_its_error(
    tmp_path, monkeypatch
):
    _version(tmp_path)

    def step(conn):
        conn.exec_driver_sql("ROLLBACK")
        raise ValueError("the original")

    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: step})
    with pytest.raises(ValueError, match="the original"):
        db.migrate()


@pytest.mark.parametrize("call", ["engine", "session_scope"])
def test_a_step_that_calls_back_into_the_database_fails_clearly(
    tmp_path, monkeypatch, call
):
    _version(tmp_path)

    def step(conn):
        if call == "engine":
            db.engine()
        else:
            with db.session_scope():
                pass

    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: step})
    with pytest.raises(db.MigrationReentered):
        db.migrate()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(db, "MIGRATIONS", {})
    assert _status()[0] == 1  # nothing left locked or flagged


def test_the_startup_lock_is_taken_and_released_on_postgresql():
    from unittest.mock import MagicMock

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    conn = (
        engine.connect.return_value.execution_options.return_value.__enter__.return_value
    )
    with db._startup_lock(engine):
        assert "pg_advisory_lock" in str(conn.execute.call_args_list[0].args[0])
    assert "pg_advisory_unlock" in str(conn.execute.call_args_list[-1].args[0])


def test_steps_run_on_whichever_backend_is_configured():
    """On the PostgreSQL job this is the real server, lock calls included."""
    from sqlalchemy import delete as sa_delete, inspect

    stored, _required = _status()
    calls = []

    def step(conn):
        calls.append(1)
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS zz_step_probe (id INTEGER)")

    saved = (db.SCHEMA_VERSION, db.MIGRATIONS)
    try:
        with db.session_scope() as s:
            # The shared server database has its meta rows emptied between
            # tests, so the row may not exist: write it rather than edit it.
            s.merge(db.Meta(key="schema_version", value="1"))
        db.SCHEMA_VERSION, db.MIGRATIONS = 2, {2: step}
        assert db.migrate() == 2
        assert db.migrate() == 2
        assert calls == [1]
    finally:
        db.SCHEMA_VERSION, db.MIGRATIONS = saved
        with db.engine().begin() as conn:
            conn.exec_driver_sql("DROP TABLE IF EXISTS zz_step_probe")
            conn.execute(sa_delete(db.Meta).where(db.Meta.key == "schema_version"))
            if stored is not None:
                conn.execute(
                    db.insert(db.Meta).values(key="schema_version", value=str(stored))
                )
    assert "zz_step_probe" not in inspect(db.engine()).get_table_names()


def test_migrate_with_no_version_row_is_baseline_one(tmp_path, monkeypatch):
    _unversion(tmp_path)
    db.engine()
    with db.session_scope() as s:
        s.query(db.Meta).filter_by(key="schema_version").delete()
    calls = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda c: calls.append(2)})
    assert db.migrate() == 2
    assert calls == [2]
    assert db.schema_status() == (2, 2)


def test_schema_status_is_read_only_and_reports_a_newer_database(tmp_path):
    db.configure(f"sqlite:///{tmp_path / 'ro.db'}")
    assert db.schema_status() == (None, db.SCHEMA_VERSION)  # nothing created
    assert db._engine is None
    db.engine()
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = str(db.SCHEMA_VERSION + 3)
    db.configure(f"sqlite:///{tmp_path / 'ro.db'}")
    assert db.schema_status() == (db.SCHEMA_VERSION + 3, db.SCHEMA_VERSION)
    with sqlite3.connect(tmp_path / "ro.db") as raw:
        raw.execute("UPDATE meta SET value='junk' WHERE key='schema_version'")
    with pytest.raises(db.SchemaVersionInvalid):
        db.schema_status()


def test_a_failing_unlock_does_not_replace_the_error():
    from unittest.mock import MagicMock

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    conn = (
        engine.connect.return_value.execution_options.return_value.__enter__.return_value
    )

    def execute(stmt, *a, **k):
        if "unlock" in str(stmt):
            raise RuntimeError("connection gone")

    conn.execute.side_effect = execute
    with pytest.raises(ValueError, match="original"):
        with db._startup_lock(engine):
            raise ValueError("original")
    conn.invalidate.assert_called_once()


def test_two_processes_are_serialised_by_the_startup_file_lock(tmp_path):
    import subprocess
    import sys

    url = f"sqlite:///{tmp_path / 'lock.db'}"
    db.configure(url)
    eng = db.engine()
    code = (
        "import sys\n"
        "from spark_pulse import db\n"
        "db.configure(sys.argv[1])\n"
        "print('ready', flush=True)\n"
        "db.engine()  # its startup waits for the lock held below\n"
        "print('started', flush=True)\n"
    )
    with db._startup_lock(eng):
        child = subprocess.Popen(
            [sys.executable, "-c", code, url],
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "SPARK_PULSE_DATABASE_URL": url},
        )
        assert child.stdout.readline().strip() == "ready"
        time.sleep(1.0)
        assert child.poll() is None  # blocked on our lock, not finished
    out, _ = child.communicate(timeout=30)
    assert "started" in out


def test_the_step_connection_waits_for_a_concurrent_writer(tmp_path):
    import threading

    _version(tmp_path)
    holder = sqlite3.connect(
        tmp_path / "v.db", isolation_level=None, check_same_thread=False
    )
    holder.execute("BEGIN IMMEDIATE")
    threading.Timer(1.0, lambda: holder.execute("COMMIT")).start()
    t = time.time()
    with db._step_transaction(db.engine()):
        pass
    assert time.time() - t >= 0.5  # busy_timeout waited rather than failing
    holder.close()


def test_a_permanent_refusal_is_cached_and_logged_once(tmp_path, monkeypatch, caplog):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = str(db.SCHEMA_VERSION + 1)
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    started = []
    real = db._startup
    monkeypatch.setattr(db, "_startup", lambda e: (started.append(1), real(e))[1])
    for _ in range(3):
        with pytest.raises(db.SchemaTooNew):
            db.engine()
    assert len(started) == 1
    assert caplog.text.count("refusing to start") == 1
    # a new URL is a new question
    db.configure(f"sqlite:///{tmp_path / 'other.db'}")
    assert db.engine() is not None


def test_schema_status_creates_nothing_for_a_missing_file(tmp_path):
    folder = tmp_path / "not" / "yet"
    db.configure(f"sqlite:///{folder / 'x.db'}")
    assert db.schema_status() == (None, db.SCHEMA_VERSION)
    assert not (tmp_path / "not").exists()


def test_schema_status_opens_an_existing_file_read_only(tmp_path):
    _version(tmp_path)
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")  # closes the engine
    before = sorted(p.name for p in tmp_path.iterdir())
    assert db.schema_status() == (db.SCHEMA_VERSION, db.SCHEMA_VERSION)
    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.parametrize("bad", ["0", "-3"])
def test_a_version_below_one_is_invalid_and_permanent(tmp_path, bad):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = bad
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    for _ in range(2):
        with pytest.raises(db.SchemaVersionInvalid, match=bad):
            db.engine()


def test_a_cached_refusal_is_raised_as_a_fresh_instance(tmp_path):
    _version(tmp_path)
    with db.session_scope() as s:
        s.get(db.Meta, "schema_version").value = "junk"
    db.configure(f"sqlite:///{tmp_path / 'v.db'}")
    errors = []
    for _ in range(2):
        with pytest.raises(db.SchemaVersionInvalid) as exc:
            db.engine()
        errors.append(exc.value)
    assert errors[0] is not errors[1]
    assert str(errors[0]) == str(errors[1])


def test_a_lock_that_cannot_be_taken_warns_and_continues(tmp_path, monkeypatch, caplog):
    import fcntl

    _version(tmp_path)

    def refuse(*_a, **_k):
        raise OSError(37, "No locks available")

    monkeypatch.setattr(fcntl, "flock", refuse)
    ran = []
    with db._startup_lock(db.engine()):
        ran.append(1)
    assert ran == [1]
    assert ".startup.lock" in caplog.text


def test_the_pending_and_task_tables_are_part_of_the_portable_schema():
    """#286: the state that must outlive a process is portable like the rest."""
    from spark_pulse import mcp_tasks, oauth_store  # noqa: F401 — register tables

    for name in ("oauth_pending", "auth_pending", "mcp_tasks"):
        table = db.Base.metadata.tables[name]
        statement = str(CreateTable(table).compile(dialect=postgresql.dialect()))
        assert "DATETIME" not in statement.upper()
        assert "AUTOINCREMENT" not in statement.upper()
    assert {"key_hash", "session_hash", "payload", "expires_at"} <= set(
        db.Base.metadata.tables["oauth_pending"].columns.keys()
    )
    assert {"state_hash", "nonce", "return_to", "expires_at"} <= set(
        db.Base.metadata.tables["auth_pending"].columns.keys()
    )
    assert {"task_id", "status", "result", "term"} <= set(
        db.Base.metadata.tables["mcp_tasks"].columns.keys()
    )
