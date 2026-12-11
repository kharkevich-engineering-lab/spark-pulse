"""The doctor's history (#272): written, read, bounded, forgotten, never leaking."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from spark_pulse import db
from spark_pulse.tools import doctor_history as dh


def report(*findings, repairs=(), healthy=None):
    items = [
        {"check": c, "status": s, "detail": f"{c} is {s}", "verdict": "x"}
        for c, s in findings
    ]
    return {
        "healthy": all(s == "ok" for _, s in findings) if healthy is None else healthy,
        "channels": ["agent"],
        "findings": items,
        "repairs": list(repairs),
    }


def repair(check="linger", applied=True, via="helper", detail="done"):
    return {
        "check": check,
        "action": "loginctl enable-linger",
        "applied": applied,
        "detail": detail,
        "via": via,
    }


def test_a_healthy_read_is_kept_once_and_then_nothing():
    healthy = report(("unit", "ok"), ("docker", "ok"))
    assert dh.record_diagnose("n1", healthy)
    assert dh.record_diagnose("n1", healthy) is None
    assert dh.record_diagnose("n1", healthy) is None
    assert dh.history("n1")["total"] == 1


def test_a_read_is_kept_when_the_statuses_change_not_when_they_repeat():
    bad = report(("unit", "ok"), ("docker", "broken"))
    assert dh.record_diagnose("n1", bad)
    assert not dh.record_diagnose("n1", bad)
    assert dh.record_diagnose("n1", report(("unit", "ok"), ("docker", "ok")))
    rows = dh.history("n1")["events"]
    assert [r["status_to"] for r in rows] == ["ok", "broken"]
    assert rows[0]["kind"] == "diagnose" and rows[0]["report"]["healthy"] is True


def test_a_treat_writes_one_treat_row_and_one_repair_row_per_repair():
    treated = report(
        ("linger", "ok"),
        repairs=[repair(), repair("docker", False, "human", "run: sudo x")],
    )
    assert dh.record_treat("n1", treated, trigger="mcp", principal="a@b.c")
    rows = dh.history("n1")["events"]
    assert [r["kind"] for r in rows] == ["repair", "repair", "treat"]
    docker, linger, treat = rows
    assert (linger["via"], linger["applied"], linger["check"]) == (
        "helper",
        True,
        "linger",
    )
    assert (docker["via"], docker["applied"]) == ("human", False)
    assert treat["trigger"] == "mcp" and treat["principal"] == "a@b.c"
    assert treat["report"]["repairs"][0]["via"] == "helper"


def test_a_transition_row():
    assert dh.record_transition("n1", "gpu", "ok", "broken", "Xid 79")
    row = dh.history("n1")["events"][0]
    assert (row["kind"], row["trigger"], row["status_from"], row["status_to"]) == (
        "transition",
        "sweep",
        "ok",
        "broken",
    )


def test_pages_walk_back_with_before_and_count_the_total():
    for i in range(5):
        dh._write("n1", [{"kind": "transition", "detail": str(i)}], now=1000.0 + i)
    first = dh.history("n1", limit=2)
    assert [r["detail"] for r in first["events"]] == ["4", "3"]
    assert first["total"] == 5
    assert first["next_before_seq"] == first["events"][-1]["seq"]
    second = dh.history("n1", limit=2, before_seq=first["next_before_seq"])
    assert [r["detail"] for r in second["events"]] == ["2", "1"]
    assert dh.history("other")["events"] == []


def test_the_per_node_cap_drops_the_oldest(monkeypatch):
    monkeypatch.setattr(dh, "MAX_PER_NODE", 3)
    for i in range(5):
        dh.record_transition("n1", "c", "ok", "warn", str(i))
    dh.record_transition("n2", "c", "ok", "warn", "other")
    held = dh.history("n1")
    assert [r["detail"] for r in held["events"]] == ["4", "3", "2"]
    assert dh.history("n2")["total"] == 1


def test_rows_older_than_the_age_limit_are_swept(monkeypatch):
    now = time.time()
    old = now - (dh.RETENTION_DAYS + 1) * 86400
    dh._write("n1", [{"kind": "transition", "detail": "old"}], now=old)
    dh._write("n1", [{"kind": "transition", "detail": "new"}], now=now)
    monkeypatch.setattr(dh, "_last_sweep", 0.0)
    dh.sweep_if_due(now)
    assert [r["detail"] for r in dh.history("n1")["events"]] == ["new"]


def test_removing_a_node_removes_its_history():
    dh.record_transition("n1", "c", "ok", "warn")
    dh.record_transition("n2", "c", "ok", "warn")
    assert dh.forget("n1") == 1
    assert dh.history("n1")["total"] == 0 and dh.history("n2")["total"] == 1


def test_history_survives_a_restart(tmp_path):
    path = tmp_path / "restart.db"
    db.configure(f"sqlite:///{path}")
    dh.record_transition("n1", "c", "ok", "broken", "kept")
    db.configure(f"sqlite:///{path}")
    assert dh.history("n1")["events"][0]["detail"] == "kept"


def test_a_password_never_reaches_any_column():
    secret = "hunter2-sudo"
    dirty = report(("x", "broken"), repairs=[repair(detail=f"sudo -S {secret} failed")])
    dirty["findings"][0]["detail"] = f"password={secret}"
    dirty["repairs"][0]["action"] = f"echo {secret} | sudo -S true"
    dh.record_treat("n1", dirty, scrub=[secret])
    dh.record_diagnose("n2", dirty, scrub=[secret])
    with db.session_scope() as s:
        dump = "\n".join(
            str(tuple(r))
            for r in s.execute(select(*dh.DoctorEventRow.__table__.c)).all()
        )
    assert dump and secret not in dump
    assert "[REDACTED]" in dump


def test_clean_redacts_credential_keys_at_any_depth():
    out = dh.clean({"a": [{"HF_TOKEN": "t", "ok": "v"}], "api_key": "k"})
    assert out == {
        "a": [{"HF_TOKEN": "[REDACTED]", "ok": "v"}],
        "api_key": "[REDACTED]",
    }


def test_a_failing_write_does_not_raise(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(dh, "session_scope", boom)
    assert dh.record_treat("n1", report(("a", "ok"), repairs=[repair()])) is False
    assert dh.record_diagnose("n1", report(("a", "broken"))) is None
    assert dh.record_transition("n1", "a", "ok", "broken") is False
    assert dh.forget("n1") == 0


@pytest.mark.parametrize(
    "statuses,expected",
    [
        (["ok"], "ok"),
        (["ok", "warn", "broken"], "broken"),
        (["unknown", "ok"], "unknown"),
    ],
)
def test_worst(statuses, expected):
    assert dh.worst(statuses) == expected


def test_a_treat_group_split_across_a_page_is_not_lost_or_repeated():
    treated = report(("a", "ok"), repairs=[repair("a"), repair("b"), repair("c")])
    dh.record_treat("n1", treated)  # all four rows share one timestamp
    seen, cursor = [], None
    while True:
        page = dh.history("n1", limit=3, before_seq=cursor)
        seen += [r["seq"] for r in page["events"]]
        cursor = page["next_before_seq"]
        if cursor is None:
            break
    assert len(seen) == 4 and len(set(seen)) == 4


def test_repeated_reads_never_push_a_treat_out(monkeypatch):
    monkeypatch.setattr(dh, "MAX_PER_NODE", 10)
    dh.record_treat("n1", report(("a", "ok"), repairs=[repair()]))
    for i in range(600):
        dh.record_diagnose("n1", report(("a", "warn")))
        dh.record_diagnose("n1", report(("a", "broken" if i % 2 else "warn")))
    kinds = [r["kind"] for r in dh.history("n1")["events"]]
    assert "treat" in kinds and "repair" in kinds
    assert dh.history("n1")["total"] <= 10


def test_the_cap_drops_reads_before_treats(monkeypatch):
    monkeypatch.setattr(dh, "MAX_PER_NODE", 4)
    dh.record_treat("n1", report(("a", "ok"), repairs=[repair()]))
    for status in ("warn", "broken", "unknown", "warn", "broken"):
        dh.record_diagnose("n1", report(("a", status)))
    kinds = [r["kind"] for r in dh.history("n1")["events"]]
    assert kinds.count("treat") == 1 and kinds.count("repair") == 1


def test_a_failed_treat_is_kept_with_its_reason_and_no_password():
    assert dh.record_treat_failure(
        "n1", "lost the node, pw hunter22", scrub=["hunter22"]
    )
    row = dh.history("n1")["events"][0]
    assert row["kind"] == "treat" and "lost the node" in row["detail"]
    assert "hunter22" not in row["detail"]


def test_a_short_password_is_not_scrubbed_everywhere():
    dh.record_treat(
        "n1", report(("a", "ok"), repairs=[repair(detail="enabled")]), scrub=["e"]
    )
    assert dh.history("n1")["events"][0]["detail"] == "enabled"


def test_free_text_uses_the_plans_value_redaction():
    dh.record_treat(
        "n1",
        report(("a", "ok"), repairs=[repair(detail='export HF_TOKEN="abc123"')]),
    )
    assert "abc123" not in dh.history("n1")["events"][0]["detail"]


def test_status_changes_of_the_sweep_become_transition_rows():
    before = [{"check": "gpu", "status": "ok"}, {"check": "ntp", "status": "ok"}]
    after = [
        {"check": "gpu", "status": "broken", "detail": "Xid 79"},
        {"check": "ntp", "status": "ok"},
        {"check": "new", "status": "warn"},
    ]
    assert dh.record_changes("n1", before, after) == 1
    row = dh.history("n1")["events"][0]
    assert (row["check"], row["status_from"], row["status_to"]) == (
        "gpu",
        "ok",
        "broken",
    )


def test_a_step_that_names_no_transport_is_stamped_with_the_one_it_ran_on():
    from spark_pulse.agent import doctor

    rep = doctor.DoctorReport(node_id="n1")
    rep.repairs.append(doctor.Repair("old", "x", True, "kept", via="ssh"))
    rep.repairs.append(doctor.Repair("a", "none", False, "stopped on an error"))
    rep.repairs.append(doctor.Repair("b", "line", False, "printed"))
    doctor._stamp(rep, 1, "helper")
    assert [r.via for r in rep.repairs] == ["ssh", "helper", "helper"]
    doctor._stamp(rep, 0, "")
    assert [r.via for r in rep.repairs] == ["ssh", "helper", "helper"]


def test_a_helper_repair_and_a_printed_one_keep_their_via():
    dh.record_treat(
        "n1",
        report(
            ("a", "ok"),
            repairs=[repair("a", True, "helper"), repair("b", False, "human")],
        ),
    )
    vias = {
        r["check"]: r["via"]
        for r in dh.history("n1")["events"]
        if r["kind"] == "repair"
    }
    assert vias == {"a": "helper", "b": "human"}


def test_unknown_is_not_a_transition():
    before = [{"check": "a", "status": "ok"}, {"check": "b", "status": "unknown"}]
    after = [{"check": "a", "status": "unknown"}, {"check": "b", "status": "broken"}]
    assert dh.record_changes("n1", before, after) == 0
    assert dh.history("n1")["total"] == 0


def test_transitions_never_push_a_treat_out(monkeypatch):
    monkeypatch.setattr(dh, "MAX_PER_NODE", 10)
    dh.record_treat("n1", report(("a", "ok"), repairs=[repair()]))
    for i in range(600):
        dh.record_transition("n1", "a", "ok", "warn", str(i))
    kinds = [r["kind"] for r in dh.history("n1")["events"]]
    assert "treat" in kinds and "repair" in kinds and len(kinds) == 10


def test_the_newest_read_is_never_trimmed(monkeypatch):
    monkeypatch.setattr(dh, "MAX_PER_NODE", 3)
    dh.record_diagnose("n1", report(("a", "warn")))
    for i in range(5):
        dh.record_transition("n1", "a", "ok", "warn", str(i))
    kinds = [r["kind"] for r in dh.history("n1")["events"]]
    assert kinds.count("diagnose") == 1


def test_two_concurrent_readers_of_the_same_answer_write_one_row():
    import threading

    gate = threading.Barrier(8)
    wrote = []

    def read():
        gate.wait()
        wrote.append(dh.record_diagnose("n1", report(("a", "warn"))))

    threads = [threading.Thread(target=read) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for w in wrote if w) == 1
    assert dh.history("n1")["total"] == 1


def test_a_treat_that_never_reached_the_node_says_nothing_was_changed():
    assert dh.record_treat_failure("n1", "refused", touched=False)
    assert "nothing was changed" in dh.history("n1")["events"][0]["detail"]


def test_a_treat_that_failed_after_repairs_began_says_it_may_have_changed_the_node():
    assert dh.record_treat_failure("n1", "dropped", touched=True)
    assert "may have been changed" in dh.history("n1")["events"][0]["detail"]


@pytest.mark.asyncio
async def test_a_cancelled_history_write_still_starts_the_queued_reading(monkeypatch):
    import asyncio

    from spark_pulse.routers import nodes as nodes_router

    started = asyncio.Event()
    written = []

    def record(node_id, payload, **_caller):
        written.append(payload["n"])

    monkeypatch.setattr(nodes_router.tools.doctor_history, "record_diagnose", record)
    real_to_thread = asyncio.to_thread
    calls = {"n": 0}

    async def fake_to_thread(fn, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            await asyncio.Event().wait()
        return await real_to_thread(fn, *a, **k)

    monkeypatch.setattr(nodes_router.asyncio, "to_thread", fake_to_thread)
    write = nodes_router._start_history_write("n1", {"n": 1}, {})
    await started.wait()
    nodes_router._HISTORY_QUEUED["n1"] = (
        {"n": 2},
        {},
        nodes_router._history_generation("n1"),
    )
    write.cancel()
    await asyncio.sleep(0.2)
    assert written == [2]
    assert "n1" not in nodes_router._HISTORY_PENDING


@pytest.mark.asyncio
async def test_a_newer_history_write_waits_for_an_older_one_still_running(monkeypatch):
    import asyncio
    import threading

    from spark_pulse.routers import nodes as nodes_router

    release = threading.Event()
    entered = threading.Event()
    order = []

    def record(node_id, payload, **_caller):
        order.append(("start", payload["n"]))
        if payload["n"] == 1:
            entered.set()
            release.wait(5)
        order.append(("end", payload["n"]))

    monkeypatch.setattr(nodes_router.tools.doctor_history, "record_diagnose", record)
    first = nodes_router._start_history_write("n9", {"n": 1}, {})
    await asyncio.to_thread(entered.wait, 5)
    second = nodes_router._start_history_write("n9", {"n": 2}, {})
    await asyncio.sleep(0.1)
    assert order == [("start", 1)]
    release.set()
    await asyncio.gather(first, second)
    assert order == [("start", 1), ("end", 1), ("start", 2), ("end", 2)]


def test_an_older_history_reading_never_commits_after_a_newer_one(monkeypatch):
    from spark_pulse.routers import nodes as nodes_router

    gen = nodes_router._history_generation("n7")
    written = []
    monkeypatch.setattr(
        nodes_router.tools.doctor_history,
        "record_diagnose",
        lambda node_id, payload, **_c: written.append(payload["n"]),
    )
    # The newer reading (seq 2) wins the lock first; the older one runs after.
    nodes_router._write_history("n7", {"n": 2}, {}, 2, gen)
    nodes_router._write_history("n7", {"n": 1}, {}, 1, gen)
    assert written == [2]


def test_removing_a_node_drops_its_history_write_state(monkeypatch):
    from spark_pulse.routers import nodes as nodes_router

    written = []
    monkeypatch.setattr(
        nodes_router.tools.doctor_history,
        "record_diagnose",
        lambda node_id, payload, **_c: written.append(payload["n"]),
    )
    gen = nodes_router._history_generation("n8")
    nodes_router._write_history("n8", {"n": 1}, {}, 1, gen)
    nodes_router._HISTORY_QUEUED["n8"] = ({"n": 2}, {}, gen)
    nodes_router._forget_history_writes("n8")
    for table in (
        nodes_router._HISTORY_GEN,
        nodes_router._HISTORY_LOCKS,
        nodes_router._HISTORY_SEQ,
        nodes_router._HISTORY_WRITTEN,
        nodes_router._HISTORY_QUEUED,
    ):
        assert "n8" not in table
    # A reading taken before the removal is not written behind it.
    nodes_router._write_history("n8", {"n": 3}, {}, 2, gen)
    assert written == [1] and "n8" not in nodes_router._HISTORY_LOCKS


@pytest.mark.asyncio
async def test_a_read_in_flight_across_a_removal_writes_no_history(monkeypatch):
    from spark_pulse.routers import nodes as nodes_router

    written = []
    monkeypatch.setattr(
        nodes_router.tools.doctor_history,
        "record_diagnose",
        lambda node_id, payload, **_c: written.append(payload["n"]),
    )
    # The read takes its generation, the node is removed, then the read lands.
    gen = nodes_router._history_generation("n6")
    nodes_router._forget_history_writes("n6")
    await nodes_router._start_history_write("n6", {"n": 1}, {}, gen)
    assert written == []
    for table in (
        nodes_router._HISTORY_GEN,
        nodes_router._HISTORY_SEQ,
        nodes_router._HISTORY_PENDING,
    ):
        assert "n6" not in table


def test_a_removal_never_waits_on_a_stuck_history_write(monkeypatch):
    import threading

    from spark_pulse.routers import nodes as nodes_router

    entered, release = threading.Event(), threading.Event()
    forgotten = []

    def record(node_id, payload, *, still_current, **_c):
        entered.set()
        release.wait(5)
        if not still_current():
            forgotten.append(node_id)
        return None

    monkeypatch.setattr(nodes_router.tools.doctor_history, "record_diagnose", record)
    gen = nodes_router._history_generation("n5")
    writer = threading.Thread(
        target=nodes_router._write_history, args=("n5", {"n": 1}, {}, 1, gen)
    )
    writer.start()
    assert entered.wait(5)
    remover = threading.Thread(target=nodes_router._forget_history_writes, args=("n5",))
    remover.start()
    remover.join(1)
    assert not remover.is_alive()
    release.set()
    writer.join(5)
    # The row that landed after the removal is removed by the writer itself.
    assert forgotten == ["n5"]
    assert "n5" not in nodes_router._HISTORY_WRITTEN


def test_a_stale_write_leaves_a_re_enrolled_nodes_history_intact(monkeypatch):
    import threading

    from spark_pulse.routers import nodes as nodes_router

    real_record = dh.record_diagnose
    entered, release = threading.Event(), threading.Event()

    def stuck_after_writing(node_id, payload, **caller):
        key = real_record(node_id, payload, **caller)
        entered.set()
        release.wait(5)
        return key

    # The old node's read writes its row, then stalls before it looks again.
    old_gen = nodes_router._history_generation("n4")
    monkeypatch.setattr(
        nodes_router.tools.doctor_history, "record_diagnose", stuck_after_writing
    )
    old = threading.Thread(
        target=nodes_router._write_history,
        args=("n4", report(("a", "broken")), {}, 1, old_gen),
    )
    old.start()
    assert entered.wait(5)
    # Removed, enrolled again under the same id, and diagnosed.
    nodes_router._forget_history_writes("n4")
    dh.forget("n4")
    monkeypatch.setattr(
        nodes_router.tools.doctor_history, "record_diagnose", real_record
    )
    new_gen = nodes_router._history_generation("n4")
    nodes_router._write_history("n4", report(("a", "ok")), {}, 1, new_gen)
    release.set()
    old.join(5)
    assert not old.is_alive()
    rows = dh.history("n4")["events"]
    assert [r["status_to"] for r in rows] == ["ok"]


def test_a_re_enrolled_nodes_first_read_never_compares_with_a_stale_row(
    monkeypatch,
):
    import threading
    import time as _time

    from spark_pulse.routers import nodes as nodes_router

    real_write = dh._write
    entered, release = threading.Event(), threading.Event()
    calls = {"n": 0}

    def stalled_write(node_id, rows, now=None):
        calls["n"] += 1
        if calls["n"] == 1:
            # The old read, holding the node's lock, stalls before committing.
            entered.set()
            release.wait(5)
        return real_write(node_id, rows, now)

    monkeypatch.setattr(dh, "_write", stalled_write)
    same = report(("a", "broken"))
    old_gen = nodes_router._history_generation("n2")
    old = threading.Thread(
        target=nodes_router._write_history, args=("n2", same, {}, 1, old_gen)
    )
    old.start()
    assert entered.wait(5)
    # Removed before the old row commits, enrolled again, read with the same
    # statuses: the new read waits on the lock behind the old one.
    nodes_router._forget_history_writes("n2")
    dh.forget("n2")
    new_gen = nodes_router._history_generation("n2")
    new = threading.Thread(
        target=nodes_router._write_history, args=("n2", same, {}, 1, new_gen)
    )
    new.start()
    _time.sleep(0.2)
    release.set()
    old.join(5)
    new.join(5)
    assert not old.is_alive() and not new.is_alive()
    # The old row is gone and the new read, not a repeat of it, was kept.
    assert [r["status_to"] for r in dh.history("n2")["events"]] == ["broken"]
    assert calls["n"] == 2


def test_forget_event_drops_one_row_only():
    first = dh.record_diagnose("n3", report(("a", "broken")))
    dh.record_diagnose("n3", report(("a", "ok")))
    assert dh.forget_event(first) == 1
    assert dh.forget_event(first) == 0
    assert dh.forget_event("") == 0
    assert [r["status_to"] for r in dh.history("n3")["events"]] == ["ok"]
