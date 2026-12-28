"""What the app does with the lease (#284): loops, recovery, health, refusals."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from spark_pulse import cluster, db, tools
from spark_pulse.app import create_app
from spark_pulse.tools import leadership
from spark_pulse.tools.leadership import ControlLease

LOOPS = {
    "benchmark-sweeper",
    "setting-trial-sweeper",
    "oci-updater",
    "engine-metrics",
    "footprints",
    "host-signals",
    "usage-history",
    "node-events",
    "node-health",
    "registry-keeper",
    "reconciler",
}


@pytest.fixture(autouse=True)
def _no_standby_proxy(monkeypatch):
    """These tests are about a replica's *own* answers and refusals, which the
    standby proxy (#285) normally shields a client from. They are the defence
    for a request that reaches a standby anyway, so run them unproxied."""
    from spark_pulse import leader_proxy

    monkeypatch.setattr(leader_proxy, "is_proxied_path", lambda path: False)


@pytest.fixture
def counted(monkeypatch):
    """Count every start and stop of a leader-only loop and the recovery pass."""
    calls: dict[str, int] = {}

    def count(name):
        def inner(*_a, **_k):
            calls[name] = calls.get(name, 0) + 1

        return inner

    for module, start, stop, key in (
        (tools.reconciler, "start_reconciler", "stop_reconciler", "reconciler"),
        (tools.engine_metrics, "start_sampler", "stop_sampler", "engine-metrics"),
        (tools.footprints, "start_sampler", "stop_sampler", "footprints"),
        (tools.host_signals, "start_sampler", "stop_sampler", "host-signals"),
        (tools.usage_history, "start_sampler", "stop_sampler", "usage-history"),
        (tools.node_events, "start_sampler", "stop_sampler", "node-events"),
        (tools.node_health, "start_sampler", "stop_sampler", "node-health"),
        (tools.registry, "start_keeper", "stop_keeper", "registry-keeper"),
    ):
        monkeypatch.setattr(module, start, count(f"start:{key}"))
        monkeypatch.setattr(module, stop, count(f"stop:{key}"))

    def recovery():
        calls["recovery"] = calls.get("recovery", 0) + 1
        return []

    def reconcile():
        calls["scheduled-reconcile"] = calls.get("scheduled-reconcile", 0) + 1
        return 0

    monkeypatch.setattr(tools.deploy_dispatch, "list_deployments", recovery)
    monkeypatch.setattr(tools.scheduled_deploys, "reconcile", reconcile)
    return calls


def test_the_default_process_leads_at_start_and_starts_every_loop_once(counted):
    with TestClient(create_app()) as client:
        lease = leadership.current()
        assert lease is not None and lease.is_leader()
        assert set(leadership.registered_loop_names()) >= LOOPS
        health = client.get("/health").json()
        assert health == {"status": "ok", "role": "leader"}
        assert client.get("/health?role=leader").status_code == 200
        for key in ("reconciler", "engine-metrics", "footprints", "host-signals"):
            assert counted[f"start:{key}"] == 1
        assert counted["recovery"] == 1
        assert counted["scheduled-reconcile"] == 1
        settings = client.get("/api/settings").json()
        assert settings["environment"]["leader"]["role"] == "leader"
        assert settings["environment"]["leader"]["mode"] == "single"
    assert counted["stop:reconciler"] >= 1  # the lease stopped it on shutdown


def test_a_graceful_shutdown_releases_the_lease(counted, monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_ENFORCE_LEASE", "1")
    with TestClient(create_app()):
        pass
    with db.session_scope() as session:
        row = session.query(ControlLease).one()
        assert row.expires_at <= db_now(session)


def db_now(session):
    return session.execute(
        __import__("sqlalchemy").select(leadership._db_now(session))
    ).scalar()


def test_a_second_process_on_one_database_refuses_to_start(counted, monkeypatch):
    monkeypatch.setattr("spark_pulse.app.STARTUP_LEASE_WAIT_SECONDS", 0.0)
    monkeypatch.setenv("SPARK_PULSE_ENFORCE_LEASE", "1")
    other = leadership.Leadership(holder="elsewhere:999:zz", ha=False)
    other.tick()
    with pytest.raises(leadership.LeaseHeldElsewhere):
        with TestClient(create_app()):
            pass
    assert "start:reconciler" not in counted
    assert leadership.current() is None


@pytest.fixture
def ha(tmp_path, monkeypatch):
    """HA mode on the test database: a key, and no agent of its own."""
    key = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(key))
    monkeypatch.setenv("SPARK_PULSE_CONTROL_AGENT", "off")
    monkeypatch.setenv("SPARK_PULSE_ADVERTISE_URL", "https://replica.example")
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    # Off Linux there is no boot clock; the fallback is the monotonic one.
    monkeypatch.setattr(time, "CLOCK_BOOTTIME", 7, raising=False)
    assert cluster.ha_mode()


def test_a_standby_runs_no_loop_and_no_recovery_until_it_acquires(counted, ha):
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()) as client:
        lease = leadership.current()
        assert lease is not None and not lease.is_leader()
        assert client.get("/health").json()["role"] == "standby"
        assert client.get("/health?role=leader").status_code == 503
        leader = client.get("/api/settings").json()["environment"]["leader"]
        assert leader["role"] == "standby"
        assert leader["holder"] == "leader:1:aa"
        assert leader["url"] == "https://a.example"
        assert counted == {}  # nothing at boot on a standby

        # The leader dies; the standby's next attempt takes over.
        with db.session_scope() as session:
            session.execute(update(ControlLease).values(expires_at=0.0))
        lease.tick()
        thread = lease._gain_thread
        assert thread is not None
        thread.join(timeout=10)
        assert lease.is_leader()
        assert lease.term == 2
        assert client.get("/health?role=leader").status_code == 200
        assert counted["recovery"] == 1
        assert counted["scheduled-reconcile"] == 1
        assert counted["start:reconciler"] == 1
        # The hub now sends the lease's term.
        runtime = client.app.state.control_plane
        assert runtime.hub.epoch == 2
    assert counted["recovery"] == 1


def test_a_standby_sends_not_leader_with_a_hint(counted, ha):
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.set_agent_port(9001)
    holder.tick()
    with TestClient(create_app()) as client:
        runtime = client.app.state.control_plane
        info = runtime.server.leader_check()
        assert info is not None
        assert info.leader == "a.example:9001"
        assert info.term == 1


def test_a_leader_sends_no_not_leader(counted, ha):
    with TestClient(create_app()) as client:
        lease = leadership.current()
        lease._gain_thread.join(timeout=10)
        assert lease.is_leader()
        assert client.app.state.control_plane.server.leader_check() is None


def test_a_lost_lease_stops_the_loops_and_closes_the_streams(counted, ha):
    with TestClient(create_app()) as client:
        lease = leadership.current()
        lease._gain_thread.join(timeout=10)
        assert counted["start:reconciler"] == 1
        closed: list[bool] = []
        runtime = client.app.state.control_plane
        runtime.hub.close_all = lambda *a, **k: closed.append(True)
        with db.session_scope() as session:
            session.execute(update(ControlLease).values(holder="usurper:2:bb"))
        lease.tick()
        assert not lease.is_leader()
        assert counted["stop:reconciler"] == 1
        import time

        for _ in range(50):
            if closed:
                break
            time.sleep(0.05)
        assert closed


def test_the_ledger_is_reloaded_on_acquiring(counted, ha, monkeypatch):
    reloads: list[int] = []
    holder = leadership.Leadership(holder="leader:1:aa", ha=True, background_gain=False)
    holder.tick()
    with TestClient(create_app()) as client:
        ledger = client.app.state.control_plane.server.ledger
        monkeypatch.setattr(ledger, "reload", lambda: reloads.append(1))
        with db.session_scope() as session:
            session.execute(update(ControlLease).values(expires_at=0.0))
        leadership.current().tick()
    # once in prepare, once right before it leads
    assert reloads == [1, 1]


def test_a_too_new_database_is_never_prepared_so_the_runtime_waits(ha, monkeypatch):
    monkeypatch.setattr(
        db,
        "migrate",
        lambda: (_ for _ in ()).throw(db.SchemaTooNew(99, db.SCHEMA_VERSION)),
    )
    lease = leadership.Leadership(
        holder="a:1:aa", ha=True, background_gain=False, prepare=lambda t: db.migrate()
    )
    lease.tick()
    try:
        assert not lease.wait_prepared(0)
        assert "99" in lease.prepare_error
    finally:
        lease.stop()


def test_an_older_schema_without_the_lease_table_still_elects_and_migrates(
    ha, monkeypatch
):
    """HA leaves the migration to the leader but still creates missing tables,
    the lease's among them, so the first replica can be elected."""
    steps: list[int] = []
    url = db.database_url()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(db, "MIGRATIONS", {})
    db.configure(url)
    db.engine()
    with db.session_scope() as session:
        session.execute(__import__("sqlalchemy").text("DROP TABLE control_lease"))
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda conn: steps.append(2)})
    db.configure(url)
    db.engine()  # boot: does not migrate, but creates control_lease
    assert steps == []
    lease = leadership.Leadership(
        holder="a:1:aa", ha=True, background_gain=False, prepare=lambda t: db.migrate()
    )
    lease.tick()
    assert lease.is_leader()
    assert steps == [2]


def test_a_refused_start_stops_the_agent_runtime(counted, monkeypatch):
    from spark_pulse.agent import runtime as agent_runtime

    monkeypatch.setattr("spark_pulse.app.STARTUP_LEASE_WAIT_SECONDS", 0.0)
    monkeypatch.setenv("SPARK_PULSE_ENFORCE_LEASE", "1")
    leadership.Leadership(holder="elsewhere:999:zz", ha=False).tick()
    with pytest.raises(leadership.LeaseHeldElsewhere):
        with TestClient(create_app()):
            pass
    assert agent_runtime.current() is None


def test_every_loop_is_started_only_under_a_held_lease(counted, ha):
    """The guard: a loop a standby started is a loop outside the lease."""
    holder = leadership.Leadership(holder="leader:1:aa", ha=True, background_gain=False)
    holder.tick()
    with TestClient(create_app()):
        names = leadership.registered_loop_names()
        assert names, "no loop registered: the guard would be vacuous"
        assert not any(key.startswith("start:") for key in counted)


def test_the_loops_are_the_ones_the_lifespan_used_to_start_by_hand():
    from spark_pulse import app

    app._register_leader_loops()
    assert set(leadership.registered_loop_names()) == LOOPS


def test_an_old_schema_the_ledger_cannot_read_leads_migrates_then_starts_the_runtime(
    counted, ha, monkeypatch
):
    """After an upgrade the winner migrates before the runtime loads the
    ledger; without that order the first replica crashed on a missing column."""
    from sqlalchemy import text

    from spark_pulse.agent import runtime as agent_runtime

    url = db.database_url()
    order: list[str] = []
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(db, "MIGRATIONS", {})
    db.configure(url)
    db.engine()
    with db.session_scope() as session:
        session.execute(text("ALTER TABLE enrollment_nodes DROP COLUMN entry"))

    def step(conn):
        conn.execute(text("ALTER TABLE enrollment_nodes ADD COLUMN entry JSON"))
        order.append("migrated")

    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: step})
    db.configure(url)

    real = agent_runtime.start_runtime

    async def spy(**kwargs):
        order.append("runtime")
        return await real(**kwargs)

    monkeypatch.setattr(agent_runtime, "start_runtime", spy)
    with TestClient(create_app()):
        lease = leadership.current()
        lease._gain_thread.join(timeout=10)
        assert lease.is_leader()
    assert order == ["migrated", "runtime"]


def test_a_standby_on_an_old_schema_waits_without_touching_the_stores(ha, monkeypatch):
    import asyncio

    from spark_pulse import app as app_module

    monkeypatch.setattr(db, "schema_status", lambda: (1, 2))
    holder = leadership.Leadership(holder="leader:1:aa", ha=True, background_gain=False)
    holder.tick()
    lease = leadership.Leadership(holder="b:2:bb", ha=True, background_gain=False)

    async def run():
        task = asyncio.create_task(app_module._acquire_before_runtime(lease))
        await asyncio.sleep(1.5)
        waiting = not task.done()
        monkeypatch.setattr(db, "schema_status", lambda: (2, 2))
        await asyncio.wait_for(task, 10)
        return waiting

    try:
        assert asyncio.run(run())
    finally:
        lease.stop()


def test_simulation_shares_one_database_between_processes(counted, monkeypatch):
    """Dev, e2e and screenshot runs use one simulation file on purpose: a
    second process runs without the lease instead of refusing."""
    monkeypatch.setattr("spark_pulse.app.STARTUP_LEASE_WAIT_SECONDS", 0.0)
    monkeypatch.delenv("SPARK_PULSE_ENFORCE_LEASE", raising=False)
    leadership.Leadership(holder="elsewhere:999:zz", ha=False).tick()
    with TestClient(create_app()) as client:
        assert client.get("/health?role=leader").status_code == 200
        assert counted["start:reconciler"] == 1


def test_a_failed_prepare_on_an_old_schema_never_starts_the_runtime(ha, monkeypatch):
    import asyncio

    from spark_pulse import app as app_module

    monkeypatch.setattr(db, "schema_status", lambda: (1, 2))
    lease = leadership.Leadership(
        holder="a:1:aa",
        ha=True,
        background_gain=False,
        prepare=lambda t: (_ for _ in ()).throw(RuntimeError("migrate failed")),
    )

    async def run():
        task = asyncio.create_task(app_module._acquire_before_runtime(lease))
        await asyncio.sleep(1.5)
        waiting = not task.done()
        monkeypatch.setattr(db, "schema_status", lambda: (2, 2))
        await asyncio.wait_for(task, 10)
        return waiting

    try:
        assert asyncio.run(run())  # kept waiting: the schema is still old
        assert "migrate failed" in lease.prepare_error
    finally:
        lease.stop()


def test_a_standbys_stale_prepare_failure_does_not_block_it(ha, monkeypatch):
    """B's prepare fails, A migrates and holds: B's runtime starts."""
    import asyncio

    from spark_pulse import app as app_module

    monkeypatch.setattr(db, "schema_status", lambda: (1, 2))
    b = leadership.Leadership(
        holder="b:2:bb",
        ha=True,
        background_gain=False,
        prepare=lambda t: (_ for _ in ()).throw(RuntimeError("migrate failed")),
    )
    a = leadership.Leadership(holder="a:1:aa", ha=True, background_gain=False)

    async def run():
        task = asyncio.create_task(app_module._acquire_before_runtime(b))
        await asyncio.sleep(1.2)
        assert not task.done()
        assert b.prepare_error
        # B released its failed win; A takes the lease and migrates.
        await asyncio.to_thread(a.tick)
        monkeypatch.setattr(db, "schema_status", lambda: (2, 2))
        b._retry_at = 0.0
        await asyncio.to_thread(b.tick)  # observes A holding: the failure is stale
        await asyncio.wait_for(task, 10)

    try:
        asyncio.run(run())
        assert not b.prepare_error
        assert not b.holds()
    finally:
        a.stop()
        b.stop()


def test_a_binary_older_than_the_database_never_starts_the_runtime(ha, monkeypatch):
    import asyncio

    from spark_pulse import app as app_module

    monkeypatch.setattr(db, "schema_status", lambda: (9, 2))
    lease = leadership.Leadership(
        holder="a:1:aa",
        ha=True,
        background_gain=False,
        prepare=lambda term: (_ for _ in ()).throw(RuntimeError("too new")),
    )

    async def run():
        task = asyncio.create_task(app_module._acquire_before_runtime(lease))
        await asyncio.sleep(1.5)
        waiting = not task.done()
        lease._prepared.set()  # let the waiting thread end
        await asyncio.wait_for(task, 10)
        return waiting

    try:
        assert asyncio.run(run())
    finally:
        lease.stop()


def test_a_runtime_that_fails_to_start_gives_the_lease_up(ha, monkeypatch):
    from spark_pulse.agent import runtime as agent_runtime

    async def boom(**kwargs):
        raise RuntimeError("no listener")

    monkeypatch.setattr(agent_runtime, "start_runtime", boom)
    with pytest.raises(RuntimeError, match="no listener"):
        with TestClient(create_app()):
            pass
    assert leadership.current() is None
    other = leadership.Leadership(holder="b:2:bb", ha=True, background_gain=False)
    other.tick()
    assert other.is_leader()  # released, not waited out


def test_not_leader_is_a_503_with_the_leader_hint_and_retry_after(ha):
    import asyncio
    import json

    from spark_pulse import app as app_module

    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()) as client:
        assert leadership.NotLeader in client.app.exception_handlers
        response = asyncio.run(
            client.app.exception_handlers[leadership.NotLeader](
                None, leadership.NotLeader("not the leader")
            )
        )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "3"
        assert response.headers["x-spark-pulse-leader"] == "https://a.example"
        body = json.loads(response.body)
        assert body["leader"] == "https://a.example" and body["term"] == 1
    assert app_module._not_leader_response is not None


def test_a_standby_that_wins_while_the_runtime_starts_hands_its_term_to_the_hub(
    counted, ha, monkeypatch
):
    from spark_pulse.agent import runtime as agent_runtime

    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    real = agent_runtime.start_runtime

    async def spy(**kwargs):
        runtime = await real(**kwargs)
        # The lease changes hands while the listeners are starting: the
        # on-acquire step runs with no hub to tell.
        with db.session_scope() as session:
            session.execute(update(ControlLease).values(expires_at=0.0))
        await asyncio.to_thread(leadership.current().tick)
        return runtime

    import asyncio

    monkeypatch.setattr(agent_runtime, "start_runtime", spy)
    with TestClient(create_app()) as client:
        lease = leadership.current()
        lease._gain_thread.join(timeout=10)
        assert lease.term == 2
        assert client.app.state.control_plane.hub.epoch == 2


def test_a_second_process_is_refused_before_it_touches_the_registry(
    counted, monkeypatch
):
    monkeypatch.setattr("spark_pulse.app.STARTUP_LEASE_WAIT_SECONDS", 0.0)
    monkeypatch.setenv("SPARK_PULSE_ENFORCE_LEASE", "1")
    leadership.Leadership(holder="elsewhere:999:zz", ha=False).tick()
    touched: list[str] = []
    monkeypatch.setattr(
        tools.node_registry, "register_self", lambda *a, **k: touched.append("reg")
    )
    monkeypatch.setattr(
        tools.discovery, "announce_self", lambda *a, **k: touched.append("mdns")
    )
    with pytest.raises(leadership.LeaseHeldElsewhere):
        with TestClient(create_app()):
            pass
    assert touched == []


def test_a_single_process_recovers_only_after_the_runtime_is_up(monkeypatch):
    """The recovery pass asks nodes through the hub: the runtime comes first."""
    from spark_pulse.agent import runtime as agent_runtime

    seen: list[bool] = []

    def recovery():
        seen.append(agent_runtime.current() is not None)
        return []

    monkeypatch.setattr(tools.deploy_dispatch, "list_deployments", recovery)
    monkeypatch.setattr(tools.scheduled_deploys, "reconcile", lambda: None)
    with TestClient(create_app()):
        lease = leadership.current()
        lease.wait_prepared(5)
        for _ in range(100):
            if seen:
                break
            time.sleep(0.05)
    assert seen and all(seen)


def test_a_failed_ha_acquire_releases_and_uninstalls(ha, monkeypatch):
    from spark_pulse import app as app_module

    async def boom(lease, *_args):
        raise RuntimeError("acquire failed")

    monkeypatch.setattr(app_module, "_acquire_before_runtime", boom)
    with pytest.raises(RuntimeError):
        with TestClient(create_app()):
            pass
    assert leadership.current() is None


def test_write_contended_maps_to_503_with_retry_after(ha):
    import asyncio

    with TestClient(create_app()) as client:
        handler = client.app.exception_handlers[leadership.WriteContended]
        response = asyncio.run(handler(None, leadership.WriteContended("busy")))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"


def test_the_reconciler_survives_a_busy_lease_row(monkeypatch):
    reconciler = tools.reconciler.Reconciler(interval=0.05)
    calls: list[int] = []

    def sweep():
        calls.append(1)
        if len(calls) == 1:
            raise leadership.WriteContended("busy")

    monkeypatch.setattr(reconciler, "sweep", sweep)
    reconciler.start()
    try:
        for _ in range(100):
            if len(calls) >= 2:
                break
            time.sleep(0.05)
    finally:
        reconciler.stop()
    assert len(calls) >= 2


def test_a_replica_waiting_on_a_newer_schema_exits_promptly_on_shutdown(
    ha, monkeypatch
):
    import asyncio
    import threading

    from spark_pulse import app as app_module

    monkeypatch.setattr(db, "schema_status", lambda: (1, 2))
    lease = leadership.Leadership(
        holder="a:1:aa", ha=True, background_gain=False, prepare=lambda t: None
    )
    # Another replica leads, so this one only stands by and waits.
    other = leadership.Leadership(holder="b:2:bb", ha=True, background_gain=False)
    other.tick()
    stop = threading.Event()

    async def run():
        task = asyncio.create_task(app_module._acquire_before_runtime(lease, stop))
        await asyncio.sleep(1.2)
        waiting = not task.done()
        stop.set()
        started = time.monotonic()
        await asyncio.wait_for(task, 5)
        return waiting, time.monotonic() - started

    try:
        waiting, took = asyncio.run(run())
    finally:
        lease.stop()
        other.stop()
    assert waiting
    assert took < 3.0


def test_a_standby_cannot_queue_a_scheduled_deploy(ha):
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()) as client:
        response = client.post(
            "/api/scheduled-deploys",
            json={"recipe_id": "x"},
        )
    assert response.status_code == 503
    assert "leader" in response.text.lower()


def test_the_finish_hook_is_installed_everywhere_and_answers_only_the_leader(
    ha, monkeypatch
):
    from spark_pulse.mock import models
    from spark_pulse.tools import scheduled_deploys

    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    seen: list[str] = []
    monkeypatch.setattr(scheduled_deploys, "for_model", lambda m: seen.append(m) or [])
    with TestClient(create_app()):
        hooks = models.add_finish_listener.__globals__["_finish_hooks"]
        assert scheduled_deploys.on_download_finished in hooks
        scheduled_deploys.on_download_finished({"model": "m", "status": "completed"})
    assert seen == []  # a standby leaves it to reconcile()


def test_a_standby_get_with_an_unredacted_record_does_not_refuse(ha):
    from spark_pulse.tools import deployment_records

    deployment_records.upsert(
        {
            "id": "r1",
            "status": "stopped",
            "runtime": "native",
            "launch_command": "docker run -e HF_TOKEN=hf_abcdef123456 img",
        }
    )
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()) as client:
        response = client.get("/api/deployments")
    assert response.status_code == 200


def test_the_lease_is_taken_and_migrated_before_any_store_is_read(ha, monkeypatch):
    order: list[str] = []
    real_migrate = db.migrate
    monkeypatch.setattr(
        db, "migrate", lambda: order.append("migrate") or real_migrate()
    )
    monkeypatch.setattr(
        tools.deployment_records,
        "check_state_file",
        lambda: order.append("check_state_file"),
    )
    with TestClient(create_app()):
        pass
    assert "migrate" in order and "check_state_file" in order
    assert order.index("migrate") < order.index("check_state_file")


def test_a_standby_never_announces_itself(ha, monkeypatch):
    announced: list[str] = []
    monkeypatch.setattr(
        tools.discovery, "announce_self", lambda *a, **k: announced.append("mdns")
    )
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()):
        assert not leadership.current().is_leader()
    assert announced == []


def test_the_leader_announces_itself_once_it_leads(ha, monkeypatch):
    announced: list[str] = []
    monkeypatch.setattr(
        tools.discovery, "announce_self", lambda *a, **k: announced.append("mdns")
    )
    with TestClient(create_app()) as client:
        leadership.current().wait_settled(10)
        assert client.get("/health").json()["role"] == "leader"
    assert announced == ["mdns"]


def test_a_standbys_nodes_are_not_reported_offline(ha):
    holder = leadership.Leadership(
        holder="leader:1:aa", url="https://a.example", ha=True, background_gain=False
    )
    holder.tick()
    with TestClient(create_app()) as client:
        nodes = client.get("/api/nodes").json()
    for node in nodes:
        assert node.get("state") != "dead"
        agent = node.get("agent") or {}
        if agent.get("enrolled") is not None and "standby" in agent:
            assert agent["standby"] is True


def test_an_older_schema_as_a_sole_ha_replica_leads_migrates_then_starts(
    ha, monkeypatch
):
    steps: list[str] = []
    url = db.database_url()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 1)
    monkeypatch.setattr(db, "MIGRATIONS", {})
    db.configure(url)
    db.engine()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 2)
    monkeypatch.setattr(db, "MIGRATIONS", {2: lambda conn: steps.append("migrate")})
    db.configure(url)
    monkeypatch.setattr(
        tools.deployment_records,
        "check_state_file",
        lambda: steps.append("check_state_file"),
    )
    with TestClient(create_app()) as client:
        lease = leadership.current()
        assert lease.wait_settled(10)
        assert lease.is_leader()
        assert client.get("/health").json()["role"] == "leader"
    assert steps[:2] == ["migrate", "check_state_file"]


def test_a_failure_reading_the_state_file_releases_the_lease(ha, monkeypatch):
    def boom():
        raise RuntimeError("cannot read")

    monkeypatch.setattr(tools.deployment_records, "check_state_file", boom)
    with pytest.raises(RuntimeError):
        with TestClient(create_app()):
            pass
    assert leadership.current() is None
    with db.session_scope() as session:
        row = session.execute(select(ControlLease)).scalars().first()
    assert row is None or row.expires_at <= time.time() + 1
