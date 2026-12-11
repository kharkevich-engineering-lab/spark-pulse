"""What spans several issues, on two replicas and one PostgreSQL (#291).

The per-issue cases live beside this file (the lease and the fence in
``test_two_replicas``, the proxy and the pending state in
``test_standby_proxy``, settings and the library in ``test_shared_state``).
These are the scenarios that join them: what a standby tells an agent and how
that moves with a failover, a lease row restored from backup, two contenders
racing for real, and the OAuth, task and library state a new leader inherits.

The ``postgres`` marker and the skip without a PostgreSQL URL come from this
directory's conftest.
"""

from __future__ import annotations

import threading
import time
from contextlib import ExitStack

import pytest
from sqlalchemy import event, select, update

from spark_pulse import db, library_store, mcp_tasks, oauth_store
from spark_pulse.agent import control_state
from spark_pulse.tools import deployment_records, leadership
from spark_pulse.tools.leadership import ControlLease, Leadership, NotLeader
from tests.integration.helpers import expire, lease, stored


def leaders_overlap(*contenders: Leadership) -> bool:
    """Whether two or more believe they lead in one instant, whatever their terms.

    Every lease's lock is held while all are read (always in the order given;
    ``tick`` never takes two, so there is no inversion), so a handover between
    two reads cannot show as two leaders.
    """
    with ExitStack() as stack:
        for contender in contenders:
            stack.enter_context(contender._lock)
        return sum(1 for c in contenders if c.is_leader()) > 1


def test_the_overlap_check_catches_two_leaders_at_the_same_term(ha_env):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    assert not leaders_overlap(a, b)
    for contender in (a, b):
        # Injected: both hold the lease at term 3, freshly renewed.
        contender._ready = contender._holds = True
        contender._term = 3
        contender._renewed_at = contender._clock()
    assert a.term == b.term == 3
    assert leaders_overlap(a, b)
    b._holds = b._ready = False
    assert not leaders_overlap(a, b)


def test_a_standby_names_the_leader_to_an_agent_and_follows_a_failover(ha_env):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    b.tick()
    assert a.is_leader() and not b.is_leader()

    assert a.leader_check(lambda: 7443)() is None  # the leader answers itself
    told = b.leader_check(lambda: 7443)()
    assert told is not None
    assert told.leader == "a.example:7443"
    assert told.endpoints[0] == "a.example:7443"
    assert "b.example:7443" in told.endpoints
    assert told.term == 1

    expire()
    b.tick()
    a.tick()
    assert b.is_leader() and not a.is_leader()
    assert b.leader_check(lambda: 7443)() is None
    moved = a.leader_check(lambda: 7443)()
    assert moved is not None
    assert moved.leader == "b.example:7443"
    assert moved.term == 2


def test_a_restored_lease_row_is_never_handed_out_below_what_agents_obeyed(ha_env):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    expire()
    b.tick()
    assert b.term == 2
    # A restore from backup puts the row back at term 1 after agents obeyed 7.
    with db.session_scope() as session:
        session.execute(update(ControlLease).values(term=1))
    assert b.raise_floor(7) == 8
    assert stored().term == 8
    with pytest.raises(control_state.TermFloorRefused):
        b.raise_floor(2**40)
    # The old leader, still at term 1, finds the row held by someone else.
    a.tick()
    assert not a.is_leader()


def test_two_contenders_racing_on_the_real_row_never_both_lead(ha_env):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    both: list[bool] = []
    errors: list[BaseException] = []
    done = threading.Event()

    def spin(contender: Leadership) -> None:
        try:
            for _ in range(25):
                contender.tick()
        except BaseException as exc:
            errors.append(exc)

    def watch() -> None:
        while not done.is_set():
            if leaders_overlap(a, b):
                both.append(True)
            time.sleep(0.001)

    watcher = threading.Thread(target=watch)
    watcher.start()
    threads = [threading.Thread(target=spin, args=(c,)) for c in (a, b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    done.set()
    watcher.join()
    assert errors == []
    assert both == []
    assert a.is_leader() != b.is_leader()
    # Not pinned to term 1: a stalled renewal may legitimately move the lease.
    assert stored().term >= 1


def test_a_deposed_leaders_late_run_write_is_refused_and_the_new_leaders_lands(
    ha_env,
):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    leadership.install(a)
    try:
        deployment_records.upsert({"id": "run-1", "status": "stopped"})
        expire()
        b.tick()
        with pytest.raises(NotLeader):
            deployment_records.update("run-1", note="late")
        leadership.install(b)
        assert "note" not in deployment_records.get("run-1")
        deployment_records.update("run-1", note="new leader")
        assert deployment_records.get("run-1")["note"] == "new leader"
    finally:
        leadership.install(None)


def test_an_authorisation_code_is_redeemed_once_across_replicas(ha_env):
    # Both callers read the code before either deletes it: a read followed by a
    # delete would hand the grant to both. The atomic delete never selects, so
    # it is not paused. Only the two redeem threads are held (a thread-local
    # flag), so a stray query elsewhere cannot stall a round.
    meet = threading.Barrier(2, timeout=5)
    redeeming = threading.local()

    def overlap(_conn, _cursor, statement, *_rest):
        if (
            getattr(redeeming, "on", False)
            and statement.lstrip().upper().startswith("SELECT")
            and "oauth_codes" in statement
        ):
            try:
                meet.wait()
            except threading.BrokenBarrierError:
                pass

    engine = db.engine()
    event.listen(engine, "after_cursor_execute", overlap)
    try:
        for round_ in range(50):
            code = oauth_store.issue_code(
                client_id="c1",
                redirect_uri="http://127.0.0.1/cb",
                code_challenge="x",
                scope="mcp",
                resource="https://r.example/mcp",
                user={"sub": "alice"},
            )
            outcomes: list[object] = []
            errors: list[BaseException] = []
            start = threading.Barrier(2)
            meet.reset()

            def redeem() -> None:
                start.wait()
                redeeming.on = True
                try:
                    outcomes.append(oauth_store.redeem_code(code))
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    redeeming.on = False

            threads = [threading.Thread(target=redeem) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            assert errors == [], round_
            grants = [o for o in outcomes if isinstance(o, dict)]
            assert len(grants) == 1, round_
            assert grants[0]["user"] == {"sub": "alice"}
    finally:
        event.remove(engine, "after_cursor_execute", overlap)


def test_an_expired_code_is_refused_and_cleared(ha_env):
    code = oauth_store.issue_code(
        client_id="c1",
        redirect_uri="http://127.0.0.1/cb",
        code_challenge="x",
        scope="mcp",
        resource="https://r.example/mcp",
        user={},
    )
    with db.session_scope() as session:
        session.execute(update(oauth_store.OAuthCode).values(expires_at=1.0))
    assert oauth_store.redeem_code(code) is None
    with db.session_scope() as session:
        assert session.execute(select(oauth_store.OAuthCode)).first() is None


def test_a_token_on_the_shared_database_rotates_and_a_replay_revokes_the_grant(ha_env):
    tokens = oauth_store.issue_tokens(
        client_id="c1", scope="mcp", resource="https://r.example/mcp", user={"sub": "a"}
    )
    assert oauth_store.access_token(tokens["access_token"])["user"] == {"sub": "a"}
    rotated = oauth_store.rotate_refresh(tokens["refresh_token"], "c1")
    assert isinstance(rotated, dict)
    assert oauth_store.access_token(tokens["access_token"]) is None
    assert oauth_store.access_token(rotated["access_token"]) is not None
    # Presenting the spent refresh token again ends the whole grant.
    assert isinstance(oauth_store.rotate_refresh(tokens["refresh_token"], "c1"), str)
    assert oauth_store.access_token(rotated["access_token"]) is None


def test_a_task_row_left_working_under_one_term_is_failed_under_the_next(ha_env):
    a, b = lease("a:1:aa", "a"), lease("b:2:bb", "b")
    a.tick()
    mcp_tasks._insert(mcp_tasks.TaskRecord(task_id="t-9", subject="alice", term=a.term))
    seen = mcp_tasks.load("t-9", "alice")
    assert seen.status == "working" and seen.term == 1
    assert mcp_tasks.load("t-9", "mallory") is None  # bound to its subject

    expire()
    b.tick()
    assert mcp_tasks.fail_stale(b.term) == 1
    ended = mcp_tasks.load("t-9", "alice")
    assert ended.status == "failed"
    assert mcp_tasks.RESTARTED in ended.error["message"]


def test_installed_oci_recipes_and_registries_follow_the_library_to_the_other_replica(
    ha_env, tmp_path, monkeypatch
):
    import spark_pulse.tools.oci_registry as oci

    monkeypatch.setattr(library_store, "pruned_dir", lambda: tmp_path / "pruned")

    def use(name: str) -> None:
        root = tmp_path / name
        monkeypatch.setattr(oci, "RECIPES_DIR", root / "recipes")
        monkeypatch.setattr(oci, "REGISTRIES_CONFIG", root / "registries.yaml")

    use("a")
    oci.RECIPES_DIR.mkdir(parents=True)
    (oci.RECIPES_DIR / "bonsai.yaml").write_text("name: Bonsai\n")
    (oci.RECIPES_DIR / "bonsai.yaml.meta").write_text("digest: abc\n")
    library_store.push(library_store.OCI_RECIPES)
    oci.add_registry({"name": "mine", "url": "oci://example/x"})

    use("b")
    library_store.sync_to_files()
    assert (oci.RECIPES_DIR / "bonsai.yaml").read_text() == "name: Bonsai\n"
    assert any(r["name"] == "mine" for r in oci._load_registries())
