"""Two control planes on one PostgreSQL: the lease and the fence (#284, #315)."""

from __future__ import annotations

import threading
import time

import pytest
from sqlalchemy import select, update

from spark_pulse import db
from spark_pulse.tools import deployment_records, leadership
from spark_pulse.tools.leadership import ControlLease, Leadership, NotLeader

RECORD = {"id": "run-1", "status": "stopped", "runtime": "native"}


def lease(holder: str, **kw) -> Leadership:
    kw.setdefault("background_gain", False)
    return Leadership(holder=holder, url="https://x.example", ha=True, **kw)


def expire() -> None:
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(expires_at=0.0))


def stored() -> ControlLease:
    with db.session_scope() as session:
        return session.execute(select(ControlLease)).scalars().one()


def test_takeover_on_postgresql_runs_every_statement(ha_env):
    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()
    a.tick()  # a renewal on the database's clock keeps the term
    assert stored().term == 1
    expire()
    b.tick()
    assert b.is_leader() and b.term == 2
    a.tick()
    assert not a.is_leader()
    # The floor, as a rolled-back row meets an agent that knows more.
    assert b.raise_floor(30) == 31
    assert stored().term == 31


def test_a_deposed_leaders_write_is_refused_and_the_new_leaders_lands(ha_env):
    old = lease("a:1:aa")
    old.tick()
    leadership.install(old)
    deployment_records.upsert(dict(RECORD))

    new = lease("b:2:bb")
    expire()
    new.tick()
    assert new.is_leader()

    # The ex-leader resumes from a long pause and writes before its own fence
    # check has run: the transaction itself refuses.
    with pytest.raises(NotLeader):
        deployment_records.upsert({**RECORD, "id": "run-2"})
    assert deployment_records.get("run-2") is None

    leadership.install(new)
    deployment_records.upsert({**RECORD, "id": "run-3"})
    assert deployment_records.get("run-3") is not None


def test_a_takeover_cannot_commit_between_the_fence_and_the_write(ha_env):
    """The fence reads the lease row FOR SHARE: a takeover waits for the
    writer's commit instead of slipping in between check and write."""
    old = lease("a:1:aa", ttl=2.0)
    old.tick()
    leadership.install(old)
    new = lease("b:2:bb", ttl=2.0)

    finished = threading.Event()
    result: dict[str, float] = {}

    def takeover() -> None:
        # Past the expiry: wins the row the moment nobody holds it.
        time.sleep(2.2)
        new.tick()
        result["took"] = time.monotonic()
        finished.set()

    with db.session_scope() as session:
        # Inside the validity window: the fence passes and holds the row.
        old.check_write(session)
        thread = threading.Thread(target=takeover)
        thread.start()
        time.sleep(2.8)  # the lease has expired and the takeover is waiting
        assert not finished.is_set()
        committed = time.monotonic()
    thread.join(timeout=10)
    assert finished.is_set()
    assert result["took"] >= committed
    assert new.is_leader()


def test_killing_the_leader_hands_off_within_the_ttl(replicas):
    first = replicas("replica-a")
    assert first.wait_until(lambda: first.role() == "leader")
    second = replicas("replica-b")
    assert second.wait_until(lambda: second.role() == "standby")
    assert second.health() == {"status": "ok", "role": "standby"}

    # Loops run in exactly one process: only the leader answers the probe.
    assert first.role() == "leader"
    first.kill()

    assert second.wait_until(
        lambda: second.role() == "leader", timeout=leadership.TTL_SECONDS * 3
    )
    assert stored().term == 2
    assert stored().holder.split(":")[0]  # a holder id names the process


def test_a_second_replica_stands_by_while_the_first_leads(replicas):
    first = replicas("replica-a")
    assert first.wait_until(lambda: first.role() == "leader")
    second = replicas("replica-b")
    assert second.wait_until(lambda: second.role() == "standby")
    roles = {first.role(), second.role()}
    assert roles == {"leader", "standby"}


def test_the_recovery_pass_runs_once_per_acquire(ha_env, monkeypatch):
    from spark_pulse import tools

    runs: list[int] = []
    monkeypatch.setattr(
        tools.deploy_dispatch, "list_deployments", lambda: runs.append(1) or []
    )

    def settle():
        tools.deploy_dispatch.list_deployments()

    a = lease("a:1:aa", settle=settle, background_gain=False)
    b = lease("b:2:bb", settle=settle, background_gain=False)
    a.tick()
    b.tick()
    a.tick()
    assert runs == [1]  # a standby ran nothing, a renewal ran nothing
    expire()
    b.tick()
    assert runs == [1, 1]


def test_renewals_keep_succeeding_under_many_fenced_writers(ha_env):
    """Share-lockers on the lease row must not starve the renew's UPDATE."""
    a = lease("a:1:aa")
    a.runtime_started()
    a.tick()
    leadership.install(a)
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer(n: int) -> None:
        i = 0
        while not stop.is_set():
            i += 1
            try:
                deployment_records.upsert(
                    {"id": f"w{n}-{i % 5}", "status": "stopped", "runtime": "native"}
                )
            except leadership.WriteContended:
                continue  # that write retries; the lease is untouched
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)
                return

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    renewals = 0
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            a.tick()
            assert a.is_leader(), "a renewal failed under writer load"
            renewals += 1
            time.sleep(0.1)
    finally:
        stop.set()
        for t in threads:
            t.join()
        leadership.uninstall(a)
        a.stop()
    assert not errors
    assert renewals > 20


def test_a_writer_waiting_longer_than_the_fence_lock_timeout_still_succeeds(ha_env):
    """The 1 s lock_timeout covers the lease share lock only, not the flush."""
    a = lease("a:1:aa")
    a.tick()
    leadership.install(a)
    deployment_records.upsert(dict(RECORD))
    holding = threading.Event()

    def hold_row() -> None:
        with db.session_scope() as session:
            row = session.get(deployment_records.DeploymentRow, "run-1")
            session.execute(
                deployment_records.DeploymentRow.__table__.update()
                .where(deployment_records.DeploymentRow.id == "run-1")
                .values(runtime="native")
            )
            assert row is not None
            holding.set()
            time.sleep(2.0)

    thread = threading.Thread(target=hold_row)
    thread.start()
    try:
        assert holding.wait(5)
        started = time.monotonic()
        deployment_records.upsert({**RECORD, "note": "after the wait"})
        assert time.monotonic() - started > 1.0
    finally:
        thread.join()
        leadership.uninstall(a)
        a.stop()
    assert deployment_records.get("run-1")["note"] == "after the wait"
