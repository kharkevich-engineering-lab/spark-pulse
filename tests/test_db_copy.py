"""Copying a database into an empty one (#442). SQLite to SQLite here, where it
runs everywhere; SQLite to PostgreSQL is ``tests/integration``."""

from __future__ import annotations

import time

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine, func, inspect, select, text

from spark_pulse import cluster, db, db_copy
from spark_pulse.cli import main
from spark_pulse.tools import event_log
from tests.sealed_fixtures import check_under, seed


@pytest.fixture
def source(tmp_path, monkeypatch):
    """A stamped SQLite database holding a row in several tables, sealed ones too."""
    key_path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key_path))
    key = cluster.cluster_key()
    # A private SQLite file whichever backend the suite runs on.
    url = f"sqlite:///{tmp_path / 'source.db'}"
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", url)
    db.configure(url)
    seeded = seed(key)
    with db.session_scope() as session:
        session.add(db.Meta(key="cluster.ca_adopted", value="1"))
        session.add(
            event_log.DeploymentEventRow(
                event_id="e1",
                resource="run-1",
                resource_type="deployment",
                event_type="x",
                message="hello",
                timestamp="t",
                recorded_at=time.time(),
            )
        )
    return url, key, seeded


def counts(url: str) -> dict[str, int]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return {
                t.name: conn.execute(select(func.count()).select_from(t)).scalar_one()
                for t in db.Base.metadata.sorted_tables
            }
    finally:
        engine.dispose()


def test_every_table_arrives_with_its_rows_and_sealed_values_open_under_the_same_key(
    source, tmp_path
):
    url, key, seeded = source
    target = f"sqlite:///{tmp_path / 'target.db'}"

    report = db_copy.copy_database(url, target)

    assert report.copied == report.verified
    assert report.copied == counts(url) == counts(target)
    assert report.copied["meta"] >= 2 and report.copied["deployment_events"] == 1
    assert report.schema_version == db.SCHEMA_VERSION
    db.configure(target)
    check_under(key, seeded)  # sealed values were copied as they are


def test_a_non_empty_target_is_refused_and_left_alone(source, tmp_path):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    db_copy.copy_database(url, target)
    before = counts(target)
    with pytest.raises(db_copy.CopyError, match="not empty"):
        db_copy.copy_database(url, target)
    assert counts(target) == before


def test_a_schema_version_mismatch_is_refused(source, tmp_path):
    url, _key, _ = source
    with db.session_scope() as session:
        session.get(db.Meta, "schema_version").value = str(db.SCHEMA_VERSION + 1)
    target = f"sqlite:///{tmp_path / 'target.db'}"
    with pytest.raises(db_copy.CopyError, match="schema version"):
        db_copy.copy_database(url, target)
    engine = create_engine(target)
    try:
        assert inspect(engine).get_table_names() == []  # not even a schema
    finally:
        engine.dispose()


def test_the_same_database_and_a_missing_source_are_refused(source, tmp_path):
    url, _key, _ = source
    with pytest.raises(db_copy.CopyError, match="same database"):
        db_copy.copy_database(url, url)
    with pytest.raises(db_copy.CopyError, match="does not exist"):
        db_copy.copy_database(f"sqlite:///{tmp_path / 'nope.db'}", "sqlite:///x.db")


def test_the_command_reports_counts_per_table(source, tmp_path):
    target = f"sqlite:///{tmp_path / 'target.db'}"
    result = CliRunner().invoke(main, ["db", "copy", "--to", target])
    assert result.exit_code == 0, result.output
    assert "deployment_events: 1 rows (target holds 1," in result.output
    assert "contents verified" in result.output
    again = CliRunner().invoke(main, ["db", "copy", "--to", target])
    assert again.exit_code == 1
    assert "not empty" in again.output


def test_the_stamp_is_copied_so_the_target_starts_without_migrating(source, tmp_path):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    db_copy.copy_database(url, target)
    engine = create_engine(target)
    try:
        with engine.connect() as conn:
            stored = conn.execute(
                text("SELECT value FROM meta WHERE key = 'schema_version'")
            ).scalar_one()
    finally:
        engine.dispose()
    assert int(stored) == db.SCHEMA_VERSION


def test_a_sql_null_in_a_json_column_stays_null_and_a_json_null_stays_json_null(
    source, tmp_path
):
    """The ORM's JSON type would write SQL NULL as the JSON text ``null``."""
    from spark_pulse import mcp_tasks

    url, _key, _ = source
    with db.session_scope() as session:
        for task_id, result, error in (("t-set", {"ok": True}, [1, 2]),):
            session.add(
                mcp_tasks.McpTask(
                    task_id=task_id,
                    subject="s",
                    created_at="x",
                    last_updated_at="x",
                    result=result,
                    error=error,
                )
            )
    # A JSON ``null`` (not SQL NULL), written below the ORM.
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO mcp_tasks (task_id, subject, status, status_message, "
                "created_at, last_updated_at, result, error, term) VALUES "
                "('t-jsonnull', 's', 'working', '', 'x', 'x', 'null', NULL, 0), "
                "('t-null', 's', 'working', '', 'x', 'x', NULL, NULL, 0)"
            )
        )
    engine.dispose()
    target = f"sqlite:///{tmp_path / 'target.db'}"

    report = db_copy.copy_database(url, target)

    assert report.digests["mcp_tasks"]
    engine = create_engine(target)
    try:
        with engine.connect() as conn:
            rows = {
                r[0]: (r[1], r[2], r[3], r[4])
                for r in conn.execute(
                    text(
                        "SELECT task_id, result IS NULL, error IS NULL, result, error "
                        "FROM mcp_tasks"
                    )
                )
            }
    finally:
        engine.dispose()
    assert rows["t-null"][:2] == (1, 1)  # SQL NULL, not the text "null"
    assert rows["t-jsonnull"][0] == 0 and rows["t-jsonnull"][2] == "null"
    assert rows["t-jsonnull"][1] == 1
    assert rows["t-set"][:2] == (0, 0)


def test_a_changed_row_fails_the_content_check(source, tmp_path, monkeypatch):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    real = db_copy._write_table

    def altering(table):
        out = real(table)
        return out

    original_insert = db_copy.insert

    def corrupting(table):
        stmt = original_insert(table)
        return stmt

    # Change one value on the way in: the count still matches, the content not.
    real_chunks = db_copy._chunks

    def tampered(conn, table, *, parse_json=False):
        for rows in real_chunks(conn, table, parse_json=parse_json):
            if parse_json and table.name == "deployment_events":
                rows[0]["message"] = "changed"
            yield rows

    monkeypatch.setattr(db_copy, "_chunks", tampered)
    with pytest.raises(db_copy.CopyError, match="differ"):
        db_copy.copy_database(url, target)


def test_a_retry_after_a_failure_reuses_the_schema_the_failure_left(
    source, tmp_path, monkeypatch
):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    real = db_copy._reset_sequences

    def fail(conn, tables):
        raise db_copy.CopyError("boom")

    monkeypatch.setattr(db_copy, "_reset_sequences", fail)
    with pytest.raises(db_copy.CopyError, match="boom"):
        db_copy.copy_database(url, target)
    assert not any(counts(target).values())  # rolled back, schema left
    monkeypatch.setattr(db_copy, "_reset_sequences", real)
    assert db_copy.copy_database(url, target).total > 0


def test_a_target_with_only_the_version_stamp_is_accepted(source, tmp_path):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    db._create_schema(db._create_engine(target))
    engine = create_engine(target)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO meta (key, value) VALUES ('schema_version', :v)"),
            {"v": str(db.SCHEMA_VERSION)},
        )
    engine.dispose()
    assert db_copy.copy_database(url, target).total > 0


def test_a_target_stamped_at_another_version_is_refused_before_any_copy(
    source, tmp_path
):
    url, _key, _ = source
    target = f"sqlite:///{tmp_path / 'target.db'}"
    db._create_schema(db._create_engine(target))
    engine = create_engine(target)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO meta (key, value) VALUES ('schema_version', '0')")
        )
    with pytest.raises(db_copy.CopyError, match="stamp is 0, older than"):
        db_copy.copy_database(url, target)
    with engine.connect() as conn:
        assert not conn.execute(text("SELECT count(*) FROM cluster_ca")).scalar()
    engine.dispose()


def test_the_digest_reads_values_by_meaning_not_by_repr():
    import datetime as dt
    import decimal

    canon = db_copy._canonical
    assert canon(True, False) == canon(1, False)
    assert canon(1, False) == canon(1.0, False) == canon(decimal.Decimal("1"), False)
    assert canon(1.5, False) == canon(decimal.Decimal("1.5"), False)
    assert canon(0.1234567890123456, False) != canon(0.123456789012, False)
    assert canon(decimal.Decimal("0.1234567890123456789"), False) != canon(
        decimal.Decimal("0.123456789012"), False
    )
    assert canon(decimal.Decimal("1.50"), False) == canon(decimal.Decimal("1.5"), False)
    aware = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)
    assert canon(aware, False) == canon(aware.replace(tzinfo=None), False)


def test_a_bad_driver_or_unreachable_server_is_a_copy_error(source, tmp_path):
    url, _key, _ = source
    with pytest.raises(db_copy.CopyError):
        db_copy.copy_database(url, "postgresql+nonexistentdriver://u:secret@h/d")
    with pytest.raises(db_copy.CopyError) as caught:
        db_copy.copy_database(url, "not a url")
    assert "secret" not in str(caught.value)


def test_the_target_url_may_come_from_the_environment_or_stdin(
    source, tmp_path, monkeypatch
):
    env_target = f"sqlite:///{tmp_path / 'env.db'}"
    monkeypatch.setenv("SPARK_PULSE_COPY_TO", env_target)
    assert CliRunner().invoke(main, ["db", "copy"]).exit_code == 0
    monkeypatch.delenv("SPARK_PULSE_COPY_TO")
    piped = CliRunner().invoke(
        main,
        ["db", "copy", "--to", "-"],
        input=f"sqlite:///{tmp_path / 'stdin.db'}\n",
    )
    assert piped.exit_code == 0, piped.output
    none = CliRunner().invoke(main, ["db", "copy"])
    assert none.exit_code == 1 and "SPARK_PULSE_COPY_TO" in none.output


def test_the_stamp_verdict_is_worded_per_case():
    problem = db_copy._stamp_problem
    assert problem(str(db.SCHEMA_VERSION)) == ""
    assert "older than" in problem("0") and "start this build" in problem("0")
    assert "no schema stamp" in problem(None)
    assert "newer than" in problem(str(db.SCHEMA_VERSION + 1))
    assert "not a version number" in problem("abc")
