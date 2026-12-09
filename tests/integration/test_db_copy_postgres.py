"""A single control plane's SQLite database copied into PostgreSQL (#442)."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import create_engine, func, select

from spark_pulse import cluster, db, db_copy
from spark_pulse.tools import event_log
from tests.sealed_fixtures import check_under, seed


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


@pytest.fixture
def sqlite_source(ha_env, tmp_path, monkeypatch):
    """The suite's PostgreSQL URL, and a seeded SQLite database to copy from."""
    postgres = db.database_url()
    key = cluster.cluster_key()
    url = f"sqlite:///{tmp_path / 'single.db'}"
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", url)
    db.configure(url)
    seeded = seed(key)
    with db.session_scope() as session:
        for n in range(3):
            session.add(
                event_log.DeploymentEventRow(
                    event_id=f"e{n}",
                    resource="run-1",
                    resource_type="deployment",
                    event_type="x",
                    message="m",
                    timestamp="t",
                    recorded_at=time.time(),
                )
            )
    yield url, postgres, key, seeded
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", postgres)
    db.configure(postgres)


def test_a_sqlite_database_arrives_in_postgres_and_its_sealed_values_still_open(
    sqlite_source, monkeypatch
):
    url, postgres, key, seeded = sqlite_source

    report = db_copy.copy_database(url, postgres)

    assert report.copied == report.verified == counts(url) == counts(postgres)
    assert report.copied["deployment_events"] == 3
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", postgres)
    db.configure(postgres)
    assert cluster.ha_mode()
    check_under(key, seeded)  # the same key, no re-sealing

    # The copied rows kept their own ids, and the sequence continues after them.
    with db.session_scope() as session:
        session.add(
            event_log.DeploymentEventRow(
                event_id="after",
                resource="run-1",
                resource_type="deployment",
                event_type="x",
                message="m",
                timestamp="t",
                recorded_at=time.time(),
            )
        )
    with db.session_scope() as session:
        seqs = sorted(session.scalars(select(event_log.DeploymentEventRow.seq)))
    assert seqs == sorted(set(seqs)) and len(seqs) == 4


def test_a_populated_postgres_is_refused_and_keeps_what_it_held(
    sqlite_source, monkeypatch
):
    url, postgres, _key, _ = sqlite_source
    db_copy.copy_database(url, postgres)
    before = counts(postgres)
    with pytest.raises(db_copy.CopyError, match="not empty"):
        db_copy.copy_database(url, postgres)
    assert counts(postgres) == before


def test_json_nulls_survive_the_copy_to_postgres(sqlite_source):
    from sqlalchemy import text

    url, postgres, _key, _ = sqlite_source
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO mcp_tasks (task_id, subject, status, status_message, "
                "created_at, last_updated_at, result, error, term) VALUES "
                "('a', 's', 'w', '', 'x', 'x', NULL, NULL, 0), "
                "('b', 's', 'w', '', 'x', 'x', 'null', '{\"k\": 1}', 0)"
            )
        )
    engine.dispose()
    db_copy.copy_database(url, postgres)
    engine = create_engine(postgres)
    try:
        with engine.connect() as conn:
            got = {
                r[0]: r[1:]
                for r in conn.execute(
                    text(
                        "SELECT task_id, result IS NULL, error IS NULL, "
                        "result::text, error::text FROM mcp_tasks"
                    )
                )
            }
    finally:
        engine.dispose()
    assert got["a"][:2] == (True, True)
    assert got["b"][0] is False and got["b"][2] == "null"
    assert got["b"][1] is False and "k" in got["b"][3]
