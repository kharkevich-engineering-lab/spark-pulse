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
    assert "deployment_events: 1 rows (target holds 1)" in result.output
    assert "counts verified" in result.output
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
