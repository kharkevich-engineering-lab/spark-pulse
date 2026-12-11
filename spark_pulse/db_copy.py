"""Copying one database into another, to move a single control plane onto
PostgreSQL without losing its history (#442).

``spark-pulse db copy --to <url>`` reads every table of the configured database
and writes it, row for row, into an **empty** target of the **same schema
version**. Sealed values are copied as they are: the cluster key is the same on
both sides, so nothing is opened or re-sealed here. The node ledger, run
history, benchmarks, customisations and OAuth grants therefore arrive intact
and the nodes stay enrolled.

Values travel as the database holds them. A JSON column is read as text and
written back with ``none_as_null`` so a SQL ``NULL`` stays ``NULL`` and a JSON
``null`` stays JSON ``null`` (the ORM's JSON type turns the first into the
second). Each table is then checked by a content digest, not only a count.

Stop the control plane being copied first: a write after the copy is not in
the target. Refusals (a non-empty target, a version mismatch, the same
database on both sides) change nothing; a failed copy is one rolled-back
transaction on the target, which keeps its (empty) schema and can be reused.
"""

from __future__ import annotations

import datetime as dt
import decimal
import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import (
    JSON,
    MetaData,
    Table,
    Text,
    cast,
    delete,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import SQLAlchemyError

from spark_pulse import db

logger = logging.getLogger(__name__)

__all__ = ["CopyError", "CopyReport", "copy_database"]

CHUNK = 500
_STAMP = "schema_version"


class CopyError(RuntimeError):
    """The copy was refused or did not verify; the target holds nothing of it."""


@dataclass
class CopyReport:
    source: str
    target: str
    schema_version: int
    #: table -> rows copied.
    copied: dict[str, int] = field(default_factory=dict)
    #: table -> rows the target holds afterwards.
    verified: dict[str, int] = field(default_factory=dict)
    #: table -> content digest, equal on both sides or the copy raised.
    digests: dict[str, str] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.copied.values())


def _redacted(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


def _tables() -> list[Table]:
    db._load_models()
    return list(db.Base.metadata.sorted_tables)


def _json_columns(table: Table) -> set[str]:
    return {c.name for c in table.columns if isinstance(c.type, JSON)}


def _write_table(table: Table) -> Table:
    """The table as the target writes it: JSON ``None`` is SQL ``NULL``."""
    copy = table.to_metadata(MetaData())
    for column in copy.columns:
        if isinstance(column.type, JSON):
            column.type = JSON(none_as_null=True)
    return copy


def _read_select(table: Table):
    """Every column, JSON ones as the text the database holds."""
    json_cols = _json_columns(table)
    return select(
        *(
            cast(c, Text).label(c.name) if c.name in json_cols else c
            for c in table.columns
        )
    )


def _count(conn: Connection, table: Table) -> int:
    return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


def _raw_stamp(conn: Connection) -> str | None:
    return conn.execute(
        text("SELECT value FROM meta WHERE key = :k"), {"k": _STAMP}
    ).scalar()


def _parse_stamp(raw: str | None) -> int | None:
    """The stamp as a version, or None when absent or not a number."""
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _stored_version(conn: Connection) -> int | None:
    return _parse_stamp(_raw_stamp(conn))


def _stamp_problem(raw: str | None) -> str:
    """Why a target's stamp, read once, is not this build's version; empty when
    it is."""
    if raw is None:
        return "the target has no schema stamp: copy into a new, empty database"
    stored = _parse_stamp(raw)
    if stored is None:
        return (
            f"the target's schema stamp {raw!r} is not a version number: copy "
            "into a new, empty database"
        )
    if stored == db.SCHEMA_VERSION:
        return ""
    if stored < db.SCHEMA_VERSION:
        return (
            f"the target's schema stamp is {stored}, older than this build's "
            f"{db.SCHEMA_VERSION}: start this build against the target once, "
            "so its startup migrates it, or copy into a new, empty database"
        )
    return (
        f"the target's schema stamp is {stored}, newer than this build's "
        f"{db.SCHEMA_VERSION}: use that build to copy, or copy into a new, "
        "empty database"
    )


def _existing_tables(engine: Engine) -> set[str]:
    from sqlalchemy import inspect

    return set(inspect(engine).get_table_names())


def _refuse_non_empty(engine: Engine, tables: list[Table]) -> bool:
    """Refuse a target that holds data. True when only the version stamp is
    there (a schema-only target a start left), which the copy then replaces."""
    present = _existing_tables(engine)
    filled = []
    stamp_only = False
    with engine.connect() as conn:
        for table in tables:
            if table.name not in present:
                continue
            if table.name == "meta":
                keys = {r[0] for r in conn.execute(text("SELECT key FROM meta"))}
                if keys == {_STAMP}:
                    stamp_only = True
                    problem = _stamp_problem(_raw_stamp(conn))
                    if problem:
                        raise CopyError(problem)
                elif keys:
                    filled.append("meta")
            elif _count(conn, table):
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
    return stamp_only


def _chunks(
    conn: Connection, table: Table, *, parse_json: bool = False
) -> Iterator[list[dict]]:
    """Rows in chunks. ``parse_json`` turns each JSON text into the value to
    write: SQL NULL stays None, a stored JSON ``null`` becomes ``JSON.NULL``."""
    json_cols = _json_columns(table) if parse_json else set()
    result = conn.execution_options(stream_results=True).execute(_read_select(table))
    while True:
        rows = result.mappings().fetchmany(CHUNK)
        if not rows:
            return
        out = []
        for row in rows:
            item = dict(row)
            for name in json_cols:
                raw = item[name]
                if raw is not None:
                    value = json.loads(raw)
                    item[name] = JSON.NULL if value is None else value
            out.append(item)
        yield out


def _canonical(value: Any, is_json: bool) -> str:
    if value is None:
        return "NULL"
    if is_json:
        # PostgreSQL re-spaces JSON text, so compare what it means.
        return "J" + json.dumps(
            json.loads(value), sort_keys=True, separators=(",", ":")
        )
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "B" + bytes(value).hex()
    # Dialects hand the same value back as different types (a bool as 0/1, a
    # float as Decimal, a timestamp with or without a zone): digest the
    # meaning, not the Python repr.
    if isinstance(value, bool):
        return "N" + str(int(value))
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        if isinstance(value, dt.datetime) and value.tzinfo is not None:
            value = value.astimezone(dt.timezone.utc).replace(tzinfo=None)
        elif isinstance(value, dt.time) and value.tzinfo is not None:
            offset = value.utcoffset() or dt.timedelta(0)
            base = dt.datetime.combine(dt.date(2000, 1, 1), value.replace(tzinfo=None))
            value = (base - offset).time()
        return "T" + value.isoformat()
    if isinstance(value, (int, float, decimal.Decimal)):
        # One numeric class, by value and never through a lossy float format:
        # a float contributes its shortest round-tripping repr.
        number = decimal.Decimal(repr(value)) if isinstance(value, float) else value
        return "N" + format(decimal.Decimal(number).normalize(), "f")
    return "V" + repr(value)


def _digest(conn: Connection, table: Table) -> str:
    """Order-independent digest of every row's key and raw values.

    Each row is hashed on its own and the hashes are sorted before the final
    one: the two databases may order strings differently, so row order cannot
    be part of the comparison, while the keys and every value are.
    """
    json_cols = _json_columns(table)
    names = [c.name for c in table.columns]
    rows = []
    for batch in _chunks(conn, table):
        for row in batch:
            body = "\x1f".join(_canonical(row[n], n in json_cols) for n in names)
            rows.append(hashlib.sha256(body.encode()).hexdigest())
    rows.sort()
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()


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


def _engine(url: str) -> Engine:
    try:
        return db._create_engine(url)
    except (SQLAlchemyError, ImportError, ValueError) as exc:
        raise CopyError(
            f"cannot use {_redacted(url) if '://' in url else 'the URL'}: "
            f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
        ) from None


def copy_database(source_url: str, target_url: str) -> CopyReport:
    """Copy every table of ``source_url`` into the empty ``target_url``."""
    try:
        same = make_url(source_url) == make_url(target_url)
    except (SQLAlchemyError, ValueError) as exc:
        raise CopyError(f"not a database URL: {type(exc).__name__}") from None
    if same:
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
    source = _engine(source_url)
    target = None
    try:
        target = _engine(target_url)
        return _copy(source, target, source_url, target_url, tables)
    except CopyError:
        raise
    except SQLAlchemyError as exc:
        # Driver and connection errors: the message minus anything that could
        # carry the password (SQLAlchemy's own text names the statement, not the
        # URL, but the first line is all an operator needs).
        raise CopyError(
            f"the database refused or dropped the copy ({type(exc).__name__}): "
            f"{str(exc.orig if getattr(exc, 'orig', None) else exc).splitlines()[0]}"
        ) from None
    finally:
        source.dispose()
        if target is not None:
            target.dispose()


def _copy(
    source: Engine,
    target: Engine,
    source_url: str,
    target_url: str,
    tables: list[Table],
) -> CopyReport:
    with source.connect() as conn:
        stored = _stored_version(conn) if "meta" in _existing_tables(source) else None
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
    stamp_only = _refuse_non_empty(target, tables)
    # Creating a table that exists is a no-op, so a retry on the schema a failed
    # copy left behind goes straight to the rows.
    db._create_schema(target)
    report = CopyReport(_redacted(source_url), _redacted(target_url), db.SCHEMA_VERSION)
    with source.connect() as reader, target.begin() as writer:
        if stamp_only:
            writer.execute(delete(db.Meta.__table__))
        for table in tables:
            out = _write_table(table)
            n = 0
            for rows in _chunks(reader, table, parse_json=True):
                writer.execute(insert(out), rows)
                n += len(rows)
            report.copied[table.name] = n
        _reset_sequences(writer, tables)
        # Verified inside the same transaction: a mismatch rolls it back.
        wrote = _stored_version(writer)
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
            mine, theirs = _digest(writer, table), _digest(reader, table)
            report.digests[table.name] = mine
            if mine != theirs:
                raise CopyError(
                    f"{table.name}: the rows in the target differ from the "
                    "source's; nothing was copied"
                )
    return report
