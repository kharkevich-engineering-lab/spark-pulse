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
    assert dh.record_diagnose("n1", healthy) is True
    assert dh.record_diagnose("n1", healthy) is False
    assert dh.record_diagnose("n1", healthy) is False
    assert dh.history("n1")["total"] == 1


def test_a_read_that_finds_something_or_changes_is_kept_every_time():
    bad = report(("unit", "ok"), ("docker", "broken"))
    assert dh.record_diagnose("n1", bad)
    assert dh.record_diagnose("n1", bad)
    assert dh.record_diagnose("n1", report(("unit", "ok"), ("docker", "ok")))
    rows = dh.history("n1")["events"]
    assert [r["status_to"] for r in rows] == ["ok", "broken", "broken"]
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
    second = dh.history("n1", limit=2, before=first["events"][-1]["timestamp"])
    assert [r["detail"] for r in second["events"]] == ["2", "1"]
    assert dh.history("n1", before="not a time")["events"][0]["detail"] == "4"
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
    assert dh.record_diagnose("n1", report(("a", "broken"))) is False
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
