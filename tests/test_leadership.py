"""The leader lease (#284) and the fence it puts on record writes (#315).

Every comparison the lease makes is on the database's clock, so these tests
move time by editing ``expires_at`` in the row, and move the *local* clock a
replica self-fences on through the injectable ``clock``.
"""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import select, text, update

from spark_pulse import db
from spark_pulse.agent import control_state
from spark_pulse.tools import deployment_records, leadership
from spark_pulse.tools.leadership import ControlLease, Leadership, NotLeader


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def lease(holder: str, clock: Clock | None = None, **kw) -> Leadership:
    kw.setdefault("ha", True)
    kw.setdefault("background_gain", False)
    kw.setdefault("url", f"https://{holder.split(':')[0]}.example")
    return Leadership(holder=holder, clock=clock or Clock(), **kw)


def row() -> ControlLease:
    with db.session_scope() as session:
        return session.execute(select(ControlLease)).scalars().one()


def expire_row() -> None:
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(expires_at=0.0))


# ── Acquire, renew, expire, take over ────────────────────────────────────────


def test_the_first_contender_acquires_with_term_one():
    a = lease("a:1:aa")
    a.tick()
    assert a.is_leader()
    assert a.term == 1
    assert row().holder == "a:1:aa"


def test_a_standby_does_not_acquire_a_live_lease():
    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()
    assert b.role() == "standby"
    assert b.holder_summary()["holder"] == "a:1:aa"
    assert b.holder_summary()["url"] == "https://a.example"


def test_a_renewal_keeps_the_term_and_pushes_the_expiry():
    a = lease("a:1:aa")
    a.tick()
    first = row().expires_at
    a.tick()
    a.tick()
    assert a.term == 1
    assert row().term == 1
    assert row().expires_at >= first


def test_takeover_after_expiry_raises_the_term():
    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    expire_row()
    b.tick()
    assert b.is_leader()
    assert b.term == 2
    assert row().holder == "b:2:bb"
    # The old leader finds out at its next attempt.
    a.tick()
    assert not a.is_leader()


def test_the_term_only_ever_increases_across_holders():
    terms = []
    for index in range(5):
        contender = lease(f"h{index}:{index}:xx")
        expire_row() if index else None
        contender.tick()
        terms.append(contender.term)
    assert terms == sorted(set(terms)) == [1, 2, 3, 4, 5]


def test_a_fresh_process_with_the_same_host_never_renews_as_the_old_holder():
    old = lease("a:1:aa")
    old.tick()
    new = lease("a:1:bb")  # same host and pid, new nonce
    new.tick()
    assert not new.is_leader()
    expire_row()
    new.tick()
    assert new.term == 2


def test_a_graceful_stop_releases_the_lease():
    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    a.stop()
    b.tick()
    assert b.is_leader()
    assert b.term == 2


def test_the_holder_id_is_unique_per_process_incarnation():
    assert leadership.new_holder_id() != leadership.new_holder_id()


# ── The floor ────────────────────────────────────────────────────────────────


def test_acquiring_applies_the_floor():
    a = lease("a:1:aa")
    a._floor = 40
    a.tick()
    assert a.term == 41


def test_a_rolled_back_row_recovers_through_the_floor():
    a = lease("a:1:aa")
    a.tick()
    assert a.term == 1
    # A restore from backup put the row back at term 1 after agents obeyed 7.
    terms: list[int] = []
    a._on_term = terms.append
    assert a.raise_floor(7) == 8
    assert row().term == 8
    assert terms == []  # the caller (the hub) sets its own epoch
    # A floor at or below the term changes nothing.
    assert a.raise_floor(3) == 8


def test_a_rolled_back_row_is_never_handed_out_again_by_a_new_holder():
    a = lease("a:1:aa")
    a.tick()
    expire_row()
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(term=2))
    b = lease("b:2:bb")
    b._floor = 9
    b.tick()
    assert b.term == 10


def test_an_implausible_floor_is_refused():
    a = lease("a:1:aa")
    a.tick()
    with pytest.raises(control_state.TermFloorRefused):
        a.raise_floor(2**40)
    assert a.term == 1


def test_the_hub_sends_the_leases_term(monkeypatch):
    from spark_pulse.agent.hub import AgentHub

    a = lease("a:1:aa")
    a.tick()
    hub = AgentHub(cluster_id="c", epoch=a.term, term_source=a.raise_floor)
    assert hub.epoch == 1
    assert hub.raise_term(5, "node-1") == 6
    hub.set_epoch(9)
    assert hub.epoch == 9


# ── Self-fencing ─────────────────────────────────────────────────────────────


def test_a_slow_renew_self_fences_and_then_recovers_as_a_candidate():
    clock = Clock()
    stopped: list[str] = []
    a = lease("a:1:aa", clock, on_lose=lambda: stopped.append("closed"))
    a.tick()
    assert a.is_leader()
    clock.now += 9.9
    assert a.is_leader()
    clock.now += 0.2  # past 10 s since the last successful renew was sent
    assert not a.is_leader()  # without waiting for the thread
    a.tick()
    # Nobody took the row, so the next attempt wins it back, as a new gain.
    assert stopped == ["closed"]
    assert a.is_leader()
    assert a.term == 2  # a re-gain after a self-fence is a new acquisition


def test_a_vm_freeze_is_not_leader_until_rechecked():
    clock = Clock()
    a, b = lease("a:1:aa", clock), lease("b:2:bb", Clock())
    a.tick()
    clock.now += 600.0  # suspend: the boot clock counted it
    assert not a.is_leader()
    expire_row()
    b.tick()
    a.tick()
    assert b.is_leader() and not a.is_leader()


def test_the_unreadable_lease_is_never_leader(monkeypatch):
    a = lease("a:1:aa")

    def boom(*_a, **_k):
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(a, "_attempt", boom)
    a.tick()
    assert not a.is_leader()


def test_a_leader_that_cannot_reach_the_database_self_fences(monkeypatch):
    clock = Clock()
    a = lease("a:1:aa", clock)
    a.tick()
    monkeypatch.setattr(
        a, "_attempt", lambda: (_ for _ in ()).throw(RuntimeError("down"))
    )
    clock.now += 4
    a.tick()
    assert a.is_leader()  # inside the window it keeps leading
    clock.now += 7
    a.tick()
    assert not a.is_leader()


# ── Two contenders ───────────────────────────────────────────────────────────


def test_two_contenders_in_threads_never_both_lead():
    a, b = lease("a:1:aa"), lease("b:2:bb")
    both: list[bool] = []
    done = threading.Event()

    def spin(contender: Leadership) -> None:
        for _ in range(40):
            contender.tick()

    def watch() -> None:
        while not done.is_set():
            both.append(a.is_leader() and b.is_leader())

    watcher = threading.Thread(target=watch)
    watcher.start()
    threads = [threading.Thread(target=spin, args=(c,)) for c in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    done.set()
    watcher.join()
    assert not any(both)
    assert a.is_leader() != b.is_leader()
    assert row().term == 1


# ── Loops ────────────────────────────────────────────────────────────────────


def test_loops_start_on_acquire_and_stop_on_loss():
    events: list[str] = []
    leadership.register_loop(
        "one", lambda: events.append("start-one"), lambda: events.append("stop-one")
    )
    leadership.register_loop(
        "two", lambda: events.append("start-two"), lambda: events.append("stop-two")
    )
    a, b = lease("a:1:aa", background_gain=False), lease("b:2:bb")
    a.tick()
    b.tick()
    assert events == ["start-one", "start-two"]  # the standby started nothing
    expire_row()
    b._background_gain = False
    b.tick()
    a.tick()  # a learns it lost
    assert events[2:] == ["start-one", "start-two", "stop-two", "stop-one"]
    assert leadership.registered_loop_names() == ["one", "two"]


def test_a_loop_that_cannot_start_does_not_stop_the_others():
    started: list[str] = []

    def broken():
        raise RuntimeError("no")

    leadership.register_loop("broken", broken, lambda: None)
    leadership.register_loop("ok", lambda: started.append("ok"), lambda: None)
    a = lease("a:1:aa", background_gain=False)
    a.tick()
    assert started == ["ok"]


def test_the_on_acquire_steps_run_in_order_before_the_loops():
    order: list[str] = []
    leadership.register_loop("loop", lambda: order.append("loop"), lambda: None)
    a = lease(
        "a:1:aa",
        background_gain=False,
        prepare=lambda term: order.append(f"prepare-{term}"),
        settle=lambda: order.append("settle"),
    )
    a.tick()
    a.tick()  # a renewal runs nothing again
    assert order == ["prepare-1", "settle", "loop"]


def test_a_failed_prepare_stands_down_and_releases():
    a = lease(
        "a:1:aa",
        prepare=lambda term: (_ for _ in ()).throw(RuntimeError("too new")),
    )
    b = lease("b:2:bb")
    a.tick()
    assert not a.is_leader()
    b.tick()
    assert b.is_leader()  # the released lease is free at once


def test_no_loop_runs_without_a_held_lease():
    started: list[str] = []
    leadership.register_loop("loop", lambda: started.append("x"), lambda: None)
    a, b = lease("a:1:aa", background_gain=False), lease("b:2:bb")
    a.tick()
    for _ in range(3):
        b.tick()
    assert started == ["x"]
    assert not b.is_leader()


# ── Single-process behaviour ─────────────────────────────────────────────────


def test_with_no_lease_installed_the_process_is_the_leader():
    assert leadership.current() is None
    assert leadership.is_leader()
    assert leadership.role() == "leader"


def test_the_single_node_path_reads_no_lease(monkeypatch):
    single = Leadership(holder="a:1:aa", ha=False)
    single.start()
    try:
        assert single.is_leader()
        leadership.install(single)

        def forbidden(*_a, **_k):
            raise AssertionError("the single-node path read the lease")

        monkeypatch.setattr(single, "_attempt", forbidden)
        monkeypatch.setattr(db, "session_scope", forbidden)
        assert single.is_leader()
        assert leadership.is_leader()
        leadership.fence(None)  # no HA, no fence, no session needed
        assert single.holder_summary()["mode"] == "single"
    finally:
        monkeypatch.undo()
        single.stop()


def test_single_node_never_self_fences():
    clock = Clock()
    single = Leadership(holder="a:1:aa", ha=False, clock=clock)
    single.tick()
    clock.now += 3600
    assert single.is_leader()


def test_a_second_process_on_one_database_refuses_to_start():
    first = Leadership(holder="host-a:100:aa", ha=False)
    first.start()
    try:
        second = Leadership(holder="host-b:200:bb", ha=False)
        with pytest.raises(leadership.LeaseHeldElsewhere) as caught:
            second.start(wait_for_holder=0.0)
        assert "host-a:100:aa" in str(caught.value)
    finally:
        first.stop()


def test_a_crashed_holder_is_waited_out_then_taken_over():
    crashed = Leadership(holder="host-a:100:aa", ha=False)
    crashed.tick()
    expire_row()
    second = Leadership(holder="host-b:200:bb", ha=False)
    second.start(wait_for_holder=1.0)
    try:
        assert second.is_leader()
        assert second.term == 2
    finally:
        second.stop()


def test_an_earlier_incarnation_in_this_process_is_not_a_live_holder():
    earlier = Leadership(holder="host-a:100:aa", ha=False)
    earlier.tick()  # never stopped: an app built twice in one process
    later = Leadership(holder="host-a:100:bb", ha=False)
    later.start()
    try:
        assert later.is_leader()
    finally:
        later.stop()


# ── What a standby tells an agent ────────────────────────────────────────────


def test_a_standby_names_the_leader_and_a_leader_names_nobody():
    a, b = lease("a:1:aa"), lease("b:2:bb", url="https://b.example")
    a.set_agent_port(9001)  # the leader's own agent port, not the standby's
    a.tick()
    b.tick()
    check_b = b.leader_check(lambda: 7443)
    info = check_b()
    assert info is not None
    assert info.leader == "a.example:9001"
    assert "b.example:7443" in info.endpoints
    assert info.term == 1
    assert a.leader_check(lambda: 9001)() is None


def test_a_leader_whose_port_is_unknown_is_named_without_a_guess():
    a, b = lease("a:1:aa"), lease("b:2:bb", url="https://b.example")
    a.tick()
    b.tick()
    info = b.leader_check(lambda: 7443)()
    assert info is not None and info.leader == ""


def test_the_agent_port_is_published_after_the_lease_is_held():
    a = lease("a:1:aa")
    a.tick()
    a.set_agent_port(9100)
    assert row().agent_port == 9100
    a.tick()  # renewals carry it
    assert row().agent_port == 9100


def test_an_unknown_leader_is_a_standby_with_no_hint():
    b = lease("b:2:bb")
    info = b.leader_check(lambda: 7443)()
    assert info is not None and info.leader == ""


# ── The fence on record writes (#315) ────────────────────────────────────────


RECORD = {"id": "run-1", "status": "stopped", "runtime": "native"}


def test_without_a_held_lease_writes_are_unchanged():
    deployment_records.upsert(dict(RECORD))
    assert deployment_records.get("run-1") is not None


def test_the_leader_writes_and_a_deposed_one_is_refused(held_lease):
    deployment_records.upsert(dict(RECORD))
    assert deployment_records.get("run-1") is not None

    other = lease("b:2:bb")
    expire_row()
    other.tick()
    assert other.is_leader()

    # The ex-leader has not noticed yet: it still believes it holds the lease.
    assert held_lease._holds
    with pytest.raises(NotLeader):
        deployment_records.upsert({**RECORD, "id": "run-2"})
    assert deployment_records.get("run-2") is None
    with pytest.raises(NotLeader):
        deployment_records.update("run-1", note="x")
    assert "note" not in deployment_records.get("run-1")
    assert not held_lease.is_leader()  # the refused write deposed it

    # The new leader's writes land.
    leadership.install(other)
    deployment_records.upsert({**RECORD, "id": "run-3"})
    assert deployment_records.get("run-3") is not None


def test_the_refusal_is_logged_once_per_term(held_lease, caplog):
    other = lease("b:2:bb")
    expire_row()
    other.tick()
    with caplog.at_level("ERROR", logger=leadership.__name__):
        for index in range(3):
            with pytest.raises(NotLeader):
                deployment_records.upsert({**RECORD, "id": f"r{index}"})
    refusals = [r for r in caplog.records if "refusing a run record write" in r.message]
    assert len(refusals) == 1


def test_a_noop_save_takes_no_lease_check(held_lease):
    deployment_records.upsert(dict(RECORD))
    other = lease("b:2:bb")
    expire_row()
    other.tick()
    # Nothing differs, so nothing is written and nothing is refused.
    deployment_records.upsert(dict(RECORD))


def test_a_deleting_deposed_leader_is_refused(held_lease):
    deployment_records.upsert(dict(RECORD))
    other = lease("b:2:bb")
    expire_row()
    other.tick()
    with pytest.raises(NotLeader):
        deployment_records.delete("run-1")
    assert deployment_records.get("run-1") is not None


def test_a_lease_that_lapsed_without_a_takeover_still_refuses(held_lease):
    expire_row()
    with pytest.raises(NotLeader):
        deployment_records.upsert({**RECORD, "id": "late"})


def test_the_lease_table_compiles_for_postgresql():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    ddl = str(CreateTable(ControlLease.__table__).compile(dialect=postgresql.dialect()))
    assert "control_lease" in ddl and "BIGINT" in ddl


def test_the_statements_compile_for_both_dialects():
    from sqlalchemy.dialects import postgresql, sqlite

    t = ControlLease.__table__
    stmt = update(t).where(t.c.name == "control").values(term=t.c.term + 1)
    for dialect in (postgresql.dialect(), sqlite.dialect()):
        assert "control_lease" in str(stmt.compile(dialect=dialect))
    assert text("select 1") is not None


# ── Locking: nothing slow under the lock ─────────────────────────────────────


def test_a_write_from_a_loop_thread_during_a_loss_does_not_deadlock(held_lease):
    """The loop's stop joins its thread; the thread is mid-write and its fence
    needs the lease lock. The lock must not be held across the stop."""
    deployment_records.upsert(dict(RECORD))
    entered = threading.Event()
    release = threading.Event()
    outcome: list[str] = []

    def work():
        entered.set()
        release.wait(5)
        try:
            deployment_records.upsert({**RECORD, "id": "from-loop"})
            outcome.append("wrote")
        except NotLeader:
            outcome.append("refused")

    worker = threading.Thread(target=work)

    def start():
        worker.start()
        entered.wait(5)

    def stop():
        release.set()
        worker.join(5)
        assert not worker.is_alive(), "the loop's write deadlocked with the stop"

    leadership.register_loop("writer", start, stop)
    held_lease._background_gain = False
    held_lease._settle_and_start(held_lease._gain_generation)
    result: list[str] = []
    finisher = threading.Thread(
        target=lambda: (held_lease._lose("test"), result.append("done"))
    )
    finisher.start()
    finisher.join(10)
    assert result == ["done"]
    assert outcome == ["refused"]


def test_a_deposed_write_only_flags_and_the_lease_thread_stops_the_loops(held_lease):
    stopped: list[str] = []
    leadership.register_loop("l", lambda: None, lambda: stopped.append("l"))
    held_lease._background_gain = False
    held_lease._settle_and_start(held_lease._gain_generation)
    other = lease("b:2:bb")
    expire_row()
    other.tick()
    with pytest.raises(NotLeader):
        deployment_records.upsert({**RECORD, "id": "x"})
    assert stopped == []  # the writer did not stop loops itself
    assert not held_lease.is_leader()
    held_lease.tick()
    assert stopped == ["l"]


def test_a_failed_prepare_stays_out_until_the_retry_and_is_not_held_elsewhere(
    monkeypatch,
):
    clock = Clock()
    a = lease(
        "a:1:aa", clock, prepare=lambda t: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    a.start()  # HA: stands by instead of raising "held elsewhere"
    a.stop(release=False)
    attempts: list[int] = []
    real = a._attempt
    monkeypatch.setattr(a, "_attempt", lambda: attempts.append(1) or real())
    a.tick()
    assert attempts == []  # inside the retry window: no win-release churn
    clock.now += leadership.GAIN_RETRY_SECONDS + 1
    a.tick()
    assert attempts == [1]


def test_a_single_process_prepare_failure_is_reported_as_such():
    single = Leadership(
        holder="a:1:aa",
        ha=False,
        prepare=lambda t: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="could not prepare to lead: boom"):
        single.start()


async def test_a_hello_with_a_higher_epoch_completes_and_never_blocks_the_loop(
    agent_server, join_agent, monkeypatch
):
    """raise_term reaches the lease from the servicer's worker thread; the
    hub sets its own epoch from the answer (no callback into the hub)."""
    import asyncio
    import time

    a = lease("a:1:aa")
    a.tick()
    hub = agent_server.hub
    hub._term_source = a.raise_floor
    hub.set_epoch(a.term)
    a._on_term = lambda term: (_ for _ in ()).throw(
        AssertionError("re-entered the hub")
    )

    real = a._attempt

    def slow():
        time.sleep(0.5)
        return real()

    monkeypatch.setattr(a, "_attempt", slow)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        known = hub.epoch + 10
        node = await join_agent("ahead", known_epoch=known, connect=False)
        await node.connect()
    finally:
        task.cancel()
    assert hub.epoch == known + 1
    assert node.epoch == known + 1
    assert ticks >= 10  # the loop kept running through the 0.5 s of database work


# ── Review round 2 ───────────────────────────────────────────────────────────


def test_a_write_after_a_floor_raised_the_term_adopts_it(held_lease):
    """raise_floor's renew commits the higher term before the process notes
    it; a write landing in that gap is the same holder, not a deposed one."""
    terms: list[int] = []
    held_lease._on_term = terms.append
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(term=5))
    deployment_records.upsert(dict(RECORD))
    assert held_lease.term == 5
    assert terms == [5]
    assert deployment_records.get("run-1") is not None
    assert held_lease.is_leader()


def test_a_floor_raised_while_writes_land_loses_nothing(held_lease):
    errors: list[BaseException] = []

    def writer():
        try:
            for index in range(30):
                deployment_records.upsert({**RECORD, "id": f"w{index}"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=writer)
    thread.start()
    for floor in (3, 6, 9):
        held_lease.raise_floor(floor)
    thread.join(10)
    assert errors == []
    assert all(deployment_records.get(f"w{i}") for i in range(30))
    assert held_lease.term == 10


def test_a_standby_cannot_raise_the_term_and_the_hub_is_left_alone():
    from spark_pulse.agent.hub import AgentHub

    a, b = lease("a:1:aa"), lease("b:2:bb")
    a.tick()
    b.tick()
    with pytest.raises(NotLeader):
        b.raise_floor(5)
    hub = AgentHub(cluster_id="c", epoch=1, term_source=b.raise_floor)
    with pytest.raises(NotLeader):
        hub.raise_term(5, "node-1")
    assert hub.epoch == 1
    assert hub._term_raisers == set()


def test_a_prepare_longer_than_the_ttl_stalls_no_renewal():
    import time

    a = Leadership(
        holder="a:1:aa",
        url="https://a.example",
        ha=True,
        ttl=0.8,
        renew_interval=0.1,
        fence_after=0.5,
        prepare=lambda term: time.sleep(1.8),
        background_gain=True,
    )
    b = lease("b:2:bb", ttl=0.8, fence_after=0.5)
    a.start()
    try:
        while not a._prepared.is_set():
            b.tick()
            assert not b.is_leader()
            time.sleep(0.1)
        assert a._prepared.wait(5)
        deadline = time.monotonic() + 5
        while not a.is_leader() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert a.is_leader()
        assert a.term == 1  # never re-acquired, never self-fenced
    finally:
        a.stop()


def test_a_gain_abandoned_while_preparing_never_goes_ready():
    import time

    gate = threading.Event()
    a = lease("a:1:aa", prepare=lambda term: gate.wait(5), background_gain=True)
    a.tick()
    expire_row()
    other = lease("b:2:bb")
    other.tick()
    a.tick()  # learns it lost while still preparing
    gate.set()
    a._gain_thread.join(5)
    time.sleep(0.1)
    assert not a.is_leader()


def test_the_holder_id_names_the_process_start(monkeypatch):
    first = leadership.new_holder_id().rsplit(":", 1)[0]
    assert leadership.new_holder_id().rsplit(":", 1)[0] == first
    monkeypatch.setattr(leadership, "process_identity", lambda: "restarted")
    assert leadership.new_holder_id().rsplit(":", 1)[0] != first


def test_same_process_detection_uses_the_start_identity_not_the_pid():
    me = Leadership(holder="h:1:idA:nn", ha=False)
    assert me._same_process_earlier("h:1:idA:oo")
    assert not me._same_process_earlier("h:1:idB:oo")  # pid reused after a restart


# ── Review round 3 ───────────────────────────────────────────────────────────


def test_an_adopted_term_notifies_after_the_commit_not_under_the_row_lock(held_lease):
    seen: list[str] = []

    def on_term(term: int) -> None:
        # By now the writer's transaction is over: the row is not locked, so
        # taking a lock another thread holds while it waits on this row is safe.
        with db.session_scope() as session:
            row = session.execute(
                select(ControlLease.term).with_for_update(nowait=False)
            ).scalar()
        seen.append(f"{term}/{row}")

    held_lease._on_term = on_term
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(term=5))
    deployment_records.upsert(dict(RECORD))
    assert seen == ["5/5"]


def test_a_raise_term_and_a_fenced_write_that_adopts_cannot_deadlock(held_lease):
    from spark_pulse.agent.hub import AgentHub

    hub = AgentHub(cluster_id="c", epoch=1, term_source=held_lease.raise_floor)
    held_lease._on_term = hub.set_epoch
    errors: list[BaseException] = []

    def raiser():
        try:
            for floor in (3, 6, 9, 12):
                hub.raise_term(floor, f"node-{floor}")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def writer():
        try:
            for index in range(40):
                deployment_records.upsert({**RECORD, "id": f"d{index}"})
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=raiser), threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads), "deadlocked"
    assert errors == []
    assert hub.epoch == held_lease.term == 13


def test_renew_statements_are_bounded_below_the_fence_window():
    statements = leadership._timeout_statements("postgresql", 10.0)
    assert statements == [
        "SET LOCAL statement_timeout = 5000",
        "SET LOCAL lock_timeout = 5000",
    ]
    assert leadership._timeout_statements("sqlite", 10.0) == []


def test_the_single_fallback_names_this_replica():
    from spark_pulse.routers.settings import _leader_block

    assert "this_replica" in _leader_block()


# ── Review round 4 ───────────────────────────────────────────────────────────


def test_the_hub_epoch_only_rises():
    from spark_pulse.agent.hub import AgentHub

    hub = AgentHub(cluster_id="c", epoch=1)
    hub._term_raisers.add("node-1")
    hub.set_epoch(7)
    assert hub.epoch == 7
    hub.set_epoch(5)  # an older callback arriving late
    hub.set_epoch(0)
    assert hub.epoch == 7
    assert hub._term_raisers == {"node-1"}  # a spent raise is never given back


def test_one_fence_per_save_commit(held_lease, monkeypatch):
    calls: list[int] = []
    real = held_lease.check_write
    monkeypatch.setattr(
        held_lease, "check_write", lambda session: calls.append(1) or real(session)
    )
    deployment_records.save([{**RECORD, "id": f"s{i}"} for i in range(6)])
    assert calls == [1]
    deployment_records.save([{**RECORD, "id": f"s{i}"} for i in range(3)])  # 3 deleted
    assert calls == [1, 1]


def test_a_noop_save_does_not_fence(held_lease, monkeypatch):
    deployment_records.save([dict(RECORD)])
    calls: list[int] = []
    monkeypatch.setattr(held_lease, "check_write", lambda session: calls.append(1))
    deployment_records.save([dict(RECORD)])
    assert calls == []


def test_a_lock_timeout_on_a_renew_is_retried_at_once(monkeypatch):
    from sqlalchemy.exc import OperationalError

    a = lease("a:1:aa")
    a.tick()
    real = a._attempt
    attempts: list[int] = []

    def flaky(*_a, **_k):
        attempts.append(1)
        if len(attempts) == 1:
            raise OperationalError(
                "UPDATE", {}, Exception("canceling statement due to lock timeout")
            )
        return real()

    monkeypatch.setattr(a, "_attempt", flaky)
    a.tick()
    assert len(attempts) == 2
    assert a.is_leader()


def test_a_slow_settle_outside_ha_does_not_let_the_lease_lapse():
    import time

    first = Leadership(
        holder="a:1:aa",
        ha=False,
        ttl=0.6,
        renew_interval=0.1,
        settle=lambda: time.sleep(1.8),
    )
    other = lease("b:2:bb", ttl=0.6, fence_after=0.5)
    starter = threading.Thread(target=first.start)
    starter.start()
    try:
        while not first._holds:
            time.sleep(0.01)
        while starter.is_alive():
            other.tick()
            assert not other.is_leader()
            time.sleep(0.1)
        assert first.is_leader()
        assert first.term == 1
    finally:
        first.stop()


# ── Review round 5 ───────────────────────────────────────────────────────────


def test_a_transient_first_read_failure_is_retried_not_unleased(monkeypatch):
    a = lease("a:1:aa", ha=False)
    real = a._attempt
    calls: list[int] = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("connection reset")
        return real()

    monkeypatch.setattr(a, "_attempt", flaky)
    monkeypatch.setattr(leadership.time, "sleep", lambda _s: None)
    try:
        a.start(wait_for_holder=5)
        assert a.is_leader()
        assert not a._unleased
    finally:
        a.stop()


def test_a_missing_lease_table_runs_unleased(monkeypatch):
    a = lease("a:1:aa", ha=False)

    def boom():
        raise RuntimeError("no such table: control_lease")

    monkeypatch.setattr(a, "_attempt", boom)
    try:
        a.start(wait_for_holder=0)
        assert a._unleased
    finally:
        a.stop()


def test_a_persistent_read_failure_raises_instead_of_going_unleased(monkeypatch):
    a = lease("a:1:aa", ha=False)

    def boom():
        raise RuntimeError("connection reset")

    monkeypatch.setattr(a, "_attempt", boom)
    with pytest.raises(leadership.LeaseUnreadable):
        a.start(wait_for_holder=0)
    assert not a._unleased


def test_stop_releases_the_row_even_when_the_lease_was_lost_locally():
    a = lease("a:1:aa")
    a.tick()
    a._holds = False  # lost locally, row still names this holder
    a.stop()
    import time

    assert row().expires_at <= time.time() + 1


def test_settle_steps_stop_when_the_lease_is_lost_between_them():
    ran: list[str] = []
    holder: dict[str, Leadership] = {}

    def first():
        ran.append("first")
        holder["a"]._gain_generation += 1  # the lease moved on

    a = lease("a:1:aa", settle=[first, lambda: ran.append("second")])
    holder["a"] = a
    a.tick()
    a.runtime_started()
    a.wait_prepared(2)
    a.stop()
    assert ran == ["first"]


def test_the_fence_is_rearmed_for_each_transaction_on_one_session(
    held_lease, monkeypatch
):
    calls: list[int] = []
    real = held_lease.check_write
    monkeypatch.setattr(
        held_lease, "check_write", lambda session: calls.append(1) or real(session)
    )
    with db.session_scope() as session:
        leadership.fence(session)
        session.commit()
        leadership.fence(session)
        session.commit()
    assert calls == [1, 1]


# ── Review round 6 ───────────────────────────────────────────────────────────


def _legacy_file(tmp_path, monkeypatch):
    import json

    legacy = tmp_path / "legacy-deployments.json"
    legacy.write_text(
        json.dumps([{"id": "old-1", "status": "stopped", "runtime": "native"}])
    )
    monkeypatch.setattr(deployment_records, "RECORDS_FILE", legacy)


def test_a_standby_load_with_a_pending_import_does_not_refuse(tmp_path, monkeypatch):
    _legacy_file(tmp_path, monkeypatch)
    standby = lease("b:2:bb")
    leader = lease("a:1:aa")
    leader.tick()
    standby.tick()
    assert not standby.is_leader()
    leadership.install(standby)
    try:
        assert deployment_records.load() == []  # no NotLeader, nothing imported
    finally:
        leadership.uninstall(standby)
        leader.stop()
    assert not db.is_done(deployment_records._IMPORT_KEY)


def test_the_holder_imports_the_legacy_file_without_the_fence(
    tmp_path, monkeypatch, held_lease
):
    _legacy_file(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setattr(held_lease, "check_write", lambda s: calls.append(1))
    assert [r["id"] for r in deployment_records.load()] == ["old-1"]
    assert calls == []


def test_two_ticks_cannot_both_gain():
    prepared: list[int] = []
    a = lease(
        "a:1:aa", background_gain=True, prepare=lambda term: prepared.append(term)
    )
    a.runtime_started()
    threads = [threading.Thread(target=a.tick) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert a.wait_prepared(2)
    a.stop()
    assert prepared == [1]


def test_a_regain_does_not_run_settle_on_the_lease_thread():
    release = threading.Event()
    started = threading.Event()
    runs: list[int] = []

    def slow():
        runs.append(1)
        started.set()
        release.wait(10)

    a = lease("a:1:aa", background_gain=True, settle=[slow])
    a.runtime_started()
    a.tick()  # returns without waiting for settle
    assert started.wait(5)
    release.set()
    a.stop()
    assert runs == [1]


def test_the_default_gain_is_always_in_the_background():
    a = Leadership(holder="a:1:aa", ha=False)
    assert a._background_gain is True


# ── Review round 7 ───────────────────────────────────────────────────────────


def test_holds_is_public_and_tracks_the_lease():
    a = lease("a:1:aa")
    assert not a.holds()
    a.tick()
    assert a.holds()


def test_write_contended_is_not_a_deposition(held_lease, monkeypatch):
    """A busy lease row fails that write only; the lease is still held."""

    def busy(session):
        raise leadership.WriteContended("busy")

    monkeypatch.setattr(held_lease, "check_write", busy)
    with pytest.raises(leadership.WriteContended):
        deployment_records.save([dict(RECORD)])
    assert held_lease.holds()


def test_the_hub_raises_the_term_without_holding_its_lock():
    from spark_pulse.agent.hub import AgentHub

    seen: dict = {}

    def source(floor):
        seen["locked"] = hub._term_lock.locked()
        return floor + 1

    hub = AgentHub(cluster_id="c", epoch=1, term_source=source)
    assert hub.raise_term(5, "n1") == 6
    assert seen["locked"] is False
    assert hub.epoch == 6
    hub.set_epoch(3)  # monotonic
    assert hub.epoch == 6


def test_a_refused_raise_leaves_the_hub_unchanged():
    from spark_pulse.agent.hub import AgentHub

    def refuse(floor):
        raise NotLeader("standby")

    hub = AgentHub(cluster_id="c", epoch=1, term_source=refuse)
    with pytest.raises(NotLeader):
        hub.raise_term(5, "n1")
    assert hub.epoch == 1 and hub._term_raisers == set()


# ── Review round 8 ───────────────────────────────────────────────────────────


def test_a_lock_timeout_is_retried_at_most_once_and_inside_the_budget(monkeypatch):
    from sqlalchemy.exc import OperationalError

    clock = Clock()
    a = lease("a:1:aa", clock=clock)
    a.tick()
    attempts: list[object] = []

    def always(window=None):
        attempts.append(window)
        clock.now += 9.0  # the first attempt spent most of the 10 s window
        raise OperationalError("UPDATE", {}, Exception("lock timeout"))

    monkeypatch.setattr(a, "_attempt", always)
    with pytest.raises(OperationalError):
        a._attempt_retrying()
    assert len(attempts) == 1  # too little left: no retry

    attempts.clear()
    clock.now = 0.0

    def cheap(window=None):
        attempts.append(window)
        clock.now += 0.1
        raise OperationalError("UPDATE", {}, Exception("lock timeout"))

    monkeypatch.setattr(a, "_attempt", cheap)
    with pytest.raises(OperationalError):
        a._attempt_retrying()
    assert len(attempts) == 2
    assert attempts[1] is not None and attempts[1] < a.fence_after


def test_a_stopped_lease_never_restarts_its_renew_thread():
    a = lease("a:1:aa")
    a.start()
    a.stop()
    a._ensure_thread()
    assert a._thread is None


def test_two_nodes_raising_with_one_floor_both_get_the_term():
    from spark_pulse.agent.hub import AgentHub

    gate = threading.Barrier(2)

    def source(floor):
        gate.wait(5)  # both callers are past the first look
        return floor + 1

    hub = AgentHub(cluster_id="c", epoch=1, term_source=source)
    results: list[int] = []

    def raise_it(node):
        results.append(hub.raise_term(5, node))

    threads = [threading.Thread(target=raise_it, args=(n,)) for n in ("n1", "n2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [6, 6]
    assert hub.epoch == 6
    assert hub._term_raisers == {"n1", "n2"}


def test_a_node_cannot_raise_twice_even_while_the_first_is_in_flight():
    from spark_pulse.agent import control_state
    from spark_pulse.agent.hub import AgentHub

    inside = threading.Event()
    release = threading.Event()

    def source(floor):
        inside.set()
        release.wait(5)
        return floor + 1

    hub = AgentHub(cluster_id="c", epoch=1, term_source=source)
    first = threading.Thread(target=lambda: hub.raise_term(5, "n1"))
    first.start()
    assert inside.wait(5)
    with pytest.raises(control_state.TermFloorRefused):
        hub.raise_term(6, "n1")
    release.set()
    first.join()
    assert hub.epoch == 6


# ── Review round 9 ───────────────────────────────────────────────────────────


def test_retries_after_a_rollback_run_check_write_once(held_lease, monkeypatch):
    calls: list[int] = []
    real = held_lease.check_write
    monkeypatch.setattr(
        held_lease, "check_write", lambda session: calls.append(1) or real(session)
    )
    with db.session_scope() as session:
        leadership.fence(session)
        session.rollback()
        leadership.fence(session)
        leadership.fence(session)
        session.commit()
    assert calls == [1]


def test_the_fence_registers_one_listener_per_session(held_lease):
    from sqlalchemy import event

    with db.session_scope() as session:
        for _ in range(3):
            leadership.fence(session)
            session.rollback()
        assert event.contains(session, "before_commit", leadership._check_before_commit)
        assert len(session.dispatch.before_commit) == 1


def test_a_stale_prepare_error_is_cleared_when_another_holder_is_seen():
    a = lease("a:1:aa")
    b = lease("b:2:bb", prepare=lambda t: (_ for _ in ()).throw(RuntimeError("no")))
    b.tick()
    assert b.prepare_error
    a.tick()
    b._retry_at = 0.0
    b.tick()
    assert not b.prepare_error


def test_a_watcher_survives_one_busy_lease_row(monkeypatch):
    from spark_pulse.agent.leadership import WriteContended
    from spark_pulse.tools.backends.docker import state

    calls: list[int] = []
    real_load = state._load_records

    def busy_once():
        calls.append(1)
        if len(calls) == 1:
            raise WriteContended("busy")
        return real_load()

    monkeypatch.setattr(state, "_load_records", busy_once)
    monkeypatch.setattr(state, "WRITE_RETRY_SECONDS", 0.0)
    assert state._update_record("nope", status="running") is None
    assert len(calls) == 2


def test_a_record_write_gives_up_after_its_bounded_retries(monkeypatch):
    from spark_pulse.agent.leadership import WriteContended
    from spark_pulse.tools.backends.docker import state

    def busy():
        raise WriteContended("busy")

    monkeypatch.setattr(state, "_load_records", busy)
    monkeypatch.setattr(state, "WRITE_RETRY_SECONDS", 0.0)
    with pytest.raises(WriteContended):
        state._update_record("nope", status="running")


def test_the_reconciler_does_not_mark_unknown_on_a_busy_lease_row(monkeypatch):
    from spark_pulse import tools
    from spark_pulse.agent.leadership import WriteContended
    from spark_pulse.tools import reconciler

    marks: list[str] = []
    monkeypatch.setattr(reconciler, "mark", lambda *a, **k: marks.append(a[1]))

    def busy(*_a, **_k):
        raise WriteContended("busy")

    monkeypatch.setattr(tools.deploy_dispatch, "list_deployments", busy)
    monkeypatch.setattr(tools.deploy_dispatch, "stop_deployment", busy)
    monkeypatch.setattr(tools.deploy_dispatch, "delete_deployment", busy)
    r = reconciler.Reconciler()
    with pytest.raises(WriteContended):
        r._settle("d", {"status": "running"})
    with pytest.raises(WriteContended):
        r._finish_stop("d")
    with pytest.raises(WriteContended):
        r._finish_delete("d")
    assert marks == []


# ── Review round 10 ──────────────────────────────────────────────────────────


def test_a_closed_command_gate_raises_not_leader():
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.leadership import LeadershipError

    hub = AgentHub(cluster_id="c", epoch=1)
    hub.command_gate = lambda: False
    with pytest.raises(NotLeader) as refused:
        import asyncio

        asyncio.run(hub.call("n1", object()))
    assert isinstance(refused.value, LeadershipError)


def test_a_pull_refused_by_the_gate_stops_at_once_without_retries(monkeypatch):
    from spark_pulse.tools.backends.docker import images, state

    calls: list[int] = []

    class Docker:
        def pull_image(self, *_a, **_k):
            calls.append(1)
            raise NotLeader("this control plane is not the leader")

    recorded: list[str] = []
    monkeypatch.setattr(state, "_record_error", lambda *a, **k: recorded.append("x"))
    monkeypatch.setattr(images, "PULL_RETRY_BACKOFF_SECONDS", (0.0,))
    with pytest.raises(NotLeader):
        images._pull_with_retries(Docker(), "dep", "img:1", "here", lambda p: None, {})
    assert calls == [1] and recorded == []


def test_a_settled_wait_ends_when_the_gain_is_abandoned():
    a = lease(
        "a:1:aa", background_gain=True, before_ready=lambda: 1 / 0
    )  # the ledger reload fails
    a.runtime_started()
    a.tick()
    assert a.wait_settled(5)
    assert not a.holds()
    assert a.prepare_error
    a.stop()


def test_the_ledger_is_read_again_right_before_ready():
    order: list[str] = []
    a = lease(
        "a:1:aa",
        prepare=lambda t: order.append("prepare"),
        before_ready=lambda: order.append("before_ready"),
    )
    a.tick()
    assert order == ["prepare", "before_ready"]
    assert a.is_leader()


def test_a_writer_is_refused_until_the_gain_is_ready(monkeypatch):
    a = lease("a:1:aa", background_gain=True)
    a.hold_for_runtime()
    a.tick()  # holds the row, not ready
    leadership.install(a)
    try:
        assert a.holds() and not a.is_leader()
        with pytest.raises(NotLeader):
            deployment_records.save([dict(RECORD)])
    finally:
        leadership.uninstall(a)
        a.runtime_started()
        a.stop()


# ── Review round 11 ──────────────────────────────────────────────────────────


def test_a_busy_lease_row_defers_one_record_not_the_sweep(monkeypatch):
    from spark_pulse import tools
    from spark_pulse.tools import reconciler

    records = [
        {"id": "a", "status": "running", "sync": "in_progress", "sync_intent": "stop"},
        {"id": "b", "status": "running", "sync": "in_progress", "sync_intent": "stop"},
    ]
    monkeypatch.setattr(tools.deployment_records, "load", lambda: records)
    seen: list[str] = []

    def converge(self, record, state):
        seen.append(record["id"])
        if record["id"] == "a":
            raise leadership.WriteContended("busy")
        return {"id": record["id"]}

    monkeypatch.setattr(reconciler.Reconciler, "_converge", converge)
    touched = reconciler.Reconciler().sweep()
    assert seen == ["a", "b"]
    assert touched == [{"id": "b"}]


def test_losing_the_lease_ends_the_sweep(monkeypatch):
    from spark_pulse import tools
    from spark_pulse.tools import reconciler

    records = [
        {"id": "a", "status": "running", "sync": "in_progress", "sync_intent": "stop"},
        {"id": "b", "status": "running", "sync": "in_progress", "sync_intent": "stop"},
    ]
    monkeypatch.setattr(tools.deployment_records, "load", lambda: records)
    seen: list[str] = []

    def converge(self, record, state):
        seen.append(record["id"])
        raise NotLeader("deposed")

    monkeypatch.setattr(reconciler.Reconciler, "_converge", converge)
    with pytest.raises(NotLeader):
        reconciler.Reconciler().sweep()
    assert seen == ["a"]


def test_a_refused_term_source_gives_the_nodes_raise_back():
    from spark_pulse.agent.hub import AgentHub

    def refuse(floor):
        raise NotLeader("standby")

    hub = AgentHub(cluster_id="c", epoch=1, term_source=refuse)
    for _ in range(2):  # the claim was given back: the node may try again
        with pytest.raises(NotLeader):
            hub.raise_term(5, "n1")
    assert hub._term_raisers == set()
