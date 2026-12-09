"""Copying one database into another, to move a single control plane onto
PostgreSQL without losing its history (#442).

``spark-pulse db copy --to <url>`` reads every table of the configured database
and writes it, row for row, into an **empty** target of the **same schema
version**. Sealed values are copied as they are: the cluster key is the same on
both sides, so nothing is opened or re-sealed here. The node ledger, run
history, benchmarks, customisations and OAuth grants therefore arrive intact
and the nodes stay enrolled.

Stop the control plane being copied first: a write after the copy is not in
the target. Refusals (a non-empty target, a version mismatch, the same
database on both sides) change nothing; a failed copy is one rolled-back
transaction on the target, which stays empty.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from sqlalchemy import Table, func, insert, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.url import make_url

from spark_pulse import db

logger = logging.getLogger(__name__)

__all__ = ["CopyError", "CopyReport", "copy_database"]

CHUNK = 500


class CopyError(RuntimeError):
    """The copy was refused or did not verify; the target holds nothing of it."""


@dataclass
class CopyReport:
    source: str
    target: str
    schema_version: int
    #: table -> rows copied.
    copied: dict[str, int] = field(default_factory=dict)
    #: table -> rows the target holds afterwards (equal to ``copied`` or the
    #: copy raised).
    verified: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.copied.values())


def _redacted(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


def _tables() -> list[Table]:
    db._load_models()
    return list(db.Base.metadata.sorted_tables)


def _count(conn: Connection, table: Table) -> int:
    return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def _schema_version(conn: Connection) -> int | None:
    raw = conn.execute(
        text("SELECT value FROM meta WHERE key = :k"), {"k": "schema_version"}
    ).scalar()
    return int(raw) if raw is not None else None


def _existing_tables(engine: Engine) -> set[str]:
    from sqlalchemy import inspect

    return set(inspect(engine).get_table_names())


def _refuse_non_empty(engine: Engine, tables: list[Table]) -> None:
    present = _existing_tables(engine)
    filled = []
    with engine.connect() as conn:
        for table in tables:
            if table.name in present and _count(conn, table):
                filled.append(table.name)
    if filled:
        raise CopyError(
            "the target is not empty (rows in "
            + ", ".join(filled[:6])
            + (", ..." if len(filled) > 6 else "")
            + "). Copy into a new, empty database."
        )
    foreign = sorted(present - {t.name for t in tables})
    if foreign:
        raise CopyError(
            "the target holds tables this program does not know ("
            + ", ".join(foreign[:6])
            + "). Copy into a new, empty database."
        )


def _chunks(conn: Connection, table: Table) -> Iterator[list[dict]]:
    result = conn.execution_options(stream_results=True).execute(select(table))
    while True:
        rows = result.mappings().fetchmany(CHUNK)
        if not rows:
            return
        yield [dict(r) for r in rows]


def _reset_sequences(conn: Connection, tables: list[Table]) -> None:
    """PostgreSQL: rows copied with their own ids leave the sequences at 1."""
    if conn.dialect.name != "postgresql":
        return
    for table in tables:
        column = table.autoincrement_column
        if column is None:
            continue
        conn.execute(
            text(
                f"SELECT setval(pg_get_serial_sequence('\"{table.name}\"', "
                f"'{column.name}'), COALESCE(MAX(\"{column.name}\"), 1), "
                f'MAX("{column.name}") IS NOT NULL) FROM "{table.name}"'
            )
        )


def copy_database(source_url: str, target_url: str) -> CopyReport:
    """Copy every table of ``source_url`` into the empty ``target_url``."""
    if make_url(source_url) == make_url(target_url):
        raise CopyError("the source and the target are the same database")
    tables = _tables()
    src = make_url(source_url)
    if src.get_backend_name() == "sqlite" and src.database not in (
        None,
        "",
        ":memory:",
    ):
        if not Path(src.database).exists():
            raise CopyError(f"the source database {src.database} does not exist")
    source = db._create_engine(source_url)
    target = db._create_engine(target_url)
    try:
        with source.connect() as conn:
            stored = (
                _schema_version(conn) if "meta" in _existing_tables(source) else None
            )
        if stored is None:
            raise CopyError(
                "the source database has no schema version: start the control "
                "plane against it once, so it is stamped, then stop it and copy"
            )
        if stored != db.SCHEMA_VERSION:
            raise CopyError(
                f"the source is at schema version {stored} and this build is at "
                f"{db.SCHEMA_VERSION}: start the control plane on this build "
                "once so it migrates, stop it, then copy"
            )
        _refuse_non_empty(target, tables)
        # The schema comes from this build, so the target is at SCHEMA_VERSION;
        # the copied ``meta`` row says the same, which is verified below.
        db._create_schema(target)
        report = CopyReport(
            _redacted(source_url), _redacted(target_url), db.SCHEMA_VERSION
        )
        with source.connect() as reader, target.begin() as writer:
            for table in tables:
                n = 0
                for rows in _chunks(reader, table):
                    writer.execute(insert(table), rows)
                    n += len(rows)
                report.copied[table.name] = n
            _reset_sequences(writer, tables)
            # Verified inside the same transaction: a mismatch rolls it back.
            wrote = _schema_version(writer)
            if wrote != db.SCHEMA_VERSION:
                raise CopyError(
                    f"the copy would leave schema version {wrote} in the target, "
                    f"not {db.SCHEMA_VERSION}"
                )
            for table in tables:
                have, want = _count(writer, table), _count(reader, table)
                report.verified[table.name] = have
                if have != want:
                    raise CopyError(
                        f"{table.name}: the target holds {have} rows and the "
                        f"source {want}; nothing was copied"
                    )
        return report
    finally:
        source.dispose()
        target.dispose()
