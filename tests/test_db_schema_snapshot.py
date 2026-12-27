"""A changed column needs a migration, and nothing used to say so.

``db.create_schema`` builds a missing *table* on every start, so a new table
needs no migration. A new, renamed or retyped *column* on a table that already
exists is not built, and an existing install then fails at the first query that
names it. ``tests/data/schema_v<N>.json`` is the schema as it was shipped at
``db.SCHEMA_VERSION`` == N; the live models must equal it.

When this fails:

* you changed the models: add an idempotent step to ``db.MIGRATIONS`` that
  makes the same change on an existing database, raise ``db.SCHEMA_VERSION``,
  and write the new snapshot with
  ``SPARK_PULSE_WRITE_SCHEMA_SNAPSHOT=1 pytest tests/test_db_schema_snapshot.py``;
* you raised the version and forgot the snapshot: the same command;
* you changed nothing in the models: something imported by a model module
  changed a type; undo that.

``tests/data/db_v1.sql`` is a dump of a version-1 database. It is never
regenerated: it stands for the file an install of the first release has on
disk, and the second test starts this code on it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint
from sqlalchemy.dialects import sqlite

from spark_pulse import db

DATA = Path(__file__).parent / "data"


def _type_of(column) -> str:
    """The column's type as SQL, not as SQLAlchemy spells its Python class.

    Compiled for SQLite so it does not move with a SQLAlchemy release that
    renames a type's repr; ``test_every_table_emits_postgresql_ddl`` is what
    holds the same schema to PostgreSQL.
    """
    return str(column.type.compile(dialect=sqlite.dialect()))


def _constraints_of(table) -> list[dict]:
    found = []
    for constraint in table.constraints:
        if isinstance(constraint, PrimaryKeyConstraint):
            continue
        entry: dict = {"kind": type(constraint).__name__}
        if isinstance(constraint, ForeignKeyConstraint):
            entry["columns"] = [c.name for c in constraint.columns]
            entry["refers"] = sorted(e.target_fullname for e in constraint.elements)
            entry["ondelete"] = constraint.ondelete
        elif isinstance(constraint, CheckConstraint):
            entry["sql"] = str(constraint.sqltext)
        else:
            entry["columns"] = [c.name for c in constraint.columns]
        found.append(entry)
    return sorted(found, key=lambda e: json.dumps(e, sort_keys=True))


def describe_schema() -> dict:
    db._load_models()
    tables: dict[str, dict] = {}
    for name, table in sorted(db.Base.metadata.tables.items()):
        tables[name] = {
            "columns": {
                column.name: {
                    "type": _type_of(column),
                    "nullable": bool(column.nullable),
                    "primary_key": bool(column.primary_key),
                    "default": (
                        None
                        if column.server_default is None
                        else str(getattr(column.server_default.arg, "text", ""))
                        or repr(column.server_default.arg)
                    ),
                }
                for column in table.columns
            },
            "constraints": _constraints_of(table),
            "indexes": sorted(
                [
                    {
                        "name": index.name,
                        "columns": [c.name for c in index.columns],
                        "unique": bool(index.unique),
                    }
                    for index in table.indexes
                ],
                key=lambda i: str(i["name"]),
            ),
        }
    return {"schema_version": db.SCHEMA_VERSION, "tables": tables}


def _snapshot_path() -> Path:
    return DATA / f"schema_v{db.SCHEMA_VERSION}.json"


def test_the_models_equal_the_committed_snapshot():
    live = describe_schema()
    path = _snapshot_path()
    if os.environ.get("SPARK_PULSE_WRITE_SCHEMA_SNAPSHOT"):
        path.write_text(json.dumps(live, indent=2, sort_keys=True) + "\n")
    assert path.is_file(), (
        f"{path.name} does not exist for SCHEMA_VERSION {db.SCHEMA_VERSION}: write it "
        "with SPARK_PULSE_WRITE_SCHEMA_SNAPSHOT=1 pytest tests/test_db_schema_snapshot.py"
    )
    shipped = json.loads(path.read_text())
    if live == shipped:
        return
    changed = [
        name
        for name in sorted(set(live["tables"]) | set(shipped["tables"]))
        if live["tables"].get(name) != shipped["tables"].get(name)
    ]
    pytest.fail(
        f"the models no longer match {path.name} (tables: {', '.join(changed)}). "
        "A new, renamed or retyped column on an existing table needs an idempotent "
        "step in db.MIGRATIONS and a higher db.SCHEMA_VERSION, because create_all "
        "never alters a table that exists. Then write the new snapshot with "
        "SPARK_PULSE_WRITE_SCHEMA_SNAPSHOT=1 pytest tests/test_db_schema_snapshot.py. "
        "A new table alone needs only the snapshot."
    )


def test_every_version_up_to_the_current_has_a_snapshot():
    for version in range(1, db.SCHEMA_VERSION + 1):
        assert (DATA / f"schema_v{version}.json").is_file(), version


@pytest.fixture
def engine_restored():
    """The test points the engine at its own SQLite file; put it back after."""
    previous = db.database_url()
    yield
    db.dispose()
    db.configure(previous)


def test_a_version_one_database_file_opens_and_is_brought_current(
    tmp_path, engine_restored
):
    # A SQLite file by construction (the dump is SQLite's); the PostgreSQL job
    # runs this too and must neither skip it nor leave its engine on the file.
    path = tmp_path / "v1.db"
    connection = sqlite3.connect(path)
    connection.executescript((DATA / "db_v1.sql").read_text())
    connection.commit()
    connection.close()

    db.configure(f"sqlite:///{path}")
    db.engine()
    stored, wanted = db.schema_status()
    assert stored == wanted == db.SCHEMA_VERSION

    # Every column the models declare is there, on the tables that came from
    # the v1 file as much as on the ones created since.
    live = sqlite3.connect(path)
    try:
        for name, table in db.Base.metadata.tables.items():
            have = {row[1] for row in live.execute(f'PRAGMA table_info("{name}")')}
            missing = {c.name for c in table.columns} - have
            assert not missing, f"{name} lacks {sorted(missing)} after the upgrade"
    finally:
        live.close()
