"""A month of readings in the database (``tools/metric_history.py``).

What matters: a spike survives the averaging, silence stays a hole, a restart
loses nothing that was written, and the table does not grow for ever.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from spark_pulse import mcp_tools, tools
from spark_pulse.app import create_app
from spark_pulse.db import session_scope
from spark_pulse.tools import metric_history as mh

DAY = 86400
#: A whole number of every step, so the arithmetic below is readable.
START = 1_800_000_000 // 7200 * 7200


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = float(START)

    monkeypatch.setattr(mh, "_now", lambda: Clock.now)
    monkeypatch.setattr(mh, "_last_sweep", 0.0)
    return Clock


@pytest.fixture
def recorder(clock):
    return mh.Recorder("usage")


def _gpu(uuid="u", **figures):
    return {"uuid": uuid, **figures}


def _rows(step=None):
    with session_scope() as db:
        rows = db.scalars(select(mh.MetricPointRow).order_by(mh.MetricPointRow.t))
        return [
            (r.subject, r.step, r.t, r.data) for r in rows if step in (None, r.step)
        ]


def _fill(recorder, clock, start, end, every, value=1.0, subject="n"):
    for t in range(int(start), int(end), every):
        clock.now = float(t)
        recorder.add(subject, {"t": float(t), "cpu": value})
    recorder.flush()


# ── Folding ──────────────────────────────────────────────────────────────────


def test_a_point_is_the_mean_with_its_low_and_peak(recorder, clock):
    for i, temperature in enumerate((50, 90, 52)):
        gpus = [_gpu(temperature=temperature, power=None)]
        recorder.add("n", {"t": START + i * 10.0, "cpu": None, "gpus": gpus})
    clock.now = START + 30.0
    [point] = recorder.series("n", 6 * 3600, 60)
    assert point["gpus"] == [_gpu(temperature=64.0, power=None)]
    assert point["low"]["gpus"] == [_gpu(temperature=50)]
    assert point["peak"]["gpus"] == [_gpu(temperature=90)]
    # Nobody said: unknown, not zero, and no low or peak of it.
    assert point["cpu"] is None and "cpu" not in point["peak"]
    assert point["t"] == START + 30


def test_gpus_are_told_apart_and_one_that_appears_later_is_kept(recorder, clock):
    recorder.add("n", {"t": START, "gpus": [_gpu("a", utilization=10)]})
    both = [_gpu("b", utilization=80), _gpu("a", utilization=30)]
    recorder.add("n", {"t": START + 10, "gpus": both})
    clock.now = START + 20.0
    [point] = recorder.series("n", 3600, 60)
    assert point["gpus"] == [_gpu("a", utilization=20), _gpu("b", utilization=80)]


def test_a_counter_keeps_its_last_value_and_a_reset_is_remembered(recorder, clock):
    a = {"finished_total": 900, "counter_reset": True, "gap": True}
    b = {"finished_total": 3, "counter_reset": False, "gap": False}
    recorder.add("r", {"t": START, **a})
    recorder.add("r", {"t": START + 5, **b})
    clock.now = START + 10.0
    [point] = recorder.series("r", 3600, 60)
    assert (point["finished_total"], point["counter_reset"]) == (3, True)
    assert "gap" not in point


def test_a_point_weighs_as_many_readings_as_it_holds():
    one = mh._point({"t": 0, "cpu": 100.0})
    three = mh.fold([mh._point({"t": 0, "cpu": 0.0})] * 3)
    whole = mh.fold([one, three])
    assert whole["n"] == 4 and whole["avg"]["cpu"] == 25


@pytest.mark.parametrize(
    "window, step",
    [(3600, 60), (6 * 3600, 60), (DAY, 300), (7 * DAY, 1800), (30 * DAY, 7200)],
)
def test_every_window_is_a_few_hundred_points(window, step):
    assert mh.step_for(window) == step
    assert window / step <= mh.MAX_POINTS


def test_a_step_finer_than_the_coarse_tier_is_only_asked_of_the_fine_one():
    for step in mh.STEPS:
        if step % mh.COARSE_STEP:
            assert step * mh.MAX_POINTS <= mh.FINE_KEEP_SECONDS


# ── Writing ──────────────────────────────────────────────────────────────────


def test_a_minute_is_written_when_the_next_one_begins(recorder):
    recorder.add("n", {"t": START + 50.0, "cpu": 1.0})
    assert _rows() == []
    recorder.add("n", {"t": START + 60.0, "cpu": 2.0})
    [(subject, step, t, data)] = _rows()
    assert (subject, step, t, data["n"]) == ("n", 60, START, 1)


def test_a_minute_cut_by_a_restart_is_one_point(clock):
    for value in (10.0, 30.0):
        recorder = mh.Recorder("usage")
        recorder.add("n", {"t": START + value, "cpu": value})
        recorder.flush()
    [(_, _, _, data)] = _rows()
    assert data["n"] == 2 and data["avg"]["cpu"] == 20


def test_silence_is_a_hole(recorder, clock):
    _fill(recorder, clock, START, START + 120, 10)
    _fill(recorder, clock, START + 600, START + 660, 10)
    times = [p["t"] - START for p in recorder.series("n", 3600, 60)]
    assert times == [30, 90, 630 if clock.now >= START + 630 else 650]


def test_a_database_that_cannot_be_written_does_not_stop_the_sampler(
    recorder, monkeypatch
):
    def broken():
        raise RuntimeError("disk full")

    monkeypatch.setattr(mh, "session_scope", broken)
    recorder.add("n", {"t": START, "cpu": 1.0})
    recorder.add("n", {"t": START + 60, "cpu": 1.0})
    recorder.forget("n")


def test_forgetting_a_run_drops_only_that_run(recorder, clock):
    _fill(recorder, clock, START, START + 180, 10, subject="gone")
    _fill(recorder, clock, START, START + 180, 10, subject="kept")
    recorder.add("gone", {"t": START + 200.0, "cpu": 1.0})
    recorder.forget("gone")
    assert recorder.series("gone", 3600, 60) == []
    assert {r[0] for r in _rows()} == {"kept"}


# ── Growing old ──────────────────────────────────────────────────────────────


def test_old_minutes_become_quarters_of_an_hour_and_then_go(recorder, clock):
    _fill(recorder, clock, START, START + 1800, 60, value=4.0)
    recorder.add("n", {"t": START + 60.0, "cpu": 64.0})
    recorder.flush()
    mh.sweep(START + 2 * DAY)
    assert _rows(900) == [] and len(_rows(60)) == 30

    mh.sweep(START + 2 * DAY + 900)
    [(_, _, t, data)] = _rows(900)
    assert (t, data["n"], len(_rows(60))) == (START, 16, 15)
    assert (data["avg"]["cpu"], data["low"]["cpu"], data["peak"]["cpu"]) == (
        7.75,
        4,
        64,
    )

    # Swept again, nothing is counted twice.
    mh.sweep(START + 2 * DAY + 900)
    assert _rows(900)[0][3]["n"] == 16

    mh.sweep(START + 31 * DAY)
    assert _rows() == []


def test_a_window_across_both_tiers_is_one_series(recorder, clock):
    _fill(recorder, clock, START, START + 7200, 60)
    _fill(recorder, clock, START + 3 * DAY, START + 3 * DAY + 3600, 60)
    mh.sweep(clock.now)
    assert _rows(900) and _rows(60)
    times = [p["t"] for p in recorder.series("n", 7 * DAY, 1800)]
    assert len(times) == 6 and times == sorted(times)


# ── Which one answers ────────────────────────────────────────────────────────


def test_the_live_readings_answer_an_hour_unless_a_restart_lost_part_of_it(
    recorder, clock
):
    _fill(recorder, clock, START, START + 1800, 10)
    clock.now = START + 1900.0
    assert recorder.stored_step(3600, [("n", float(START))]) is None
    # As after a restart: memory begins later than the database does.
    assert recorder.stored_step(3600, [("n", START + 1850.0)]) == 60
    assert recorder.stored_step(3600, [("n", None)]) == 60
    assert recorder.stored_step(3600, [("other", None)]) is None
    assert recorder.stored_step(DAY, [("n", float(START))]) == 300


def test_every_history_route_answers_a_month(monkeypatch):
    monkeypatch.setattr(
        tools.deploy_dispatch, "get_deployment", lambda _id: {"id": "r"}
    )
    with TestClient(create_app()) as client:
        node = client.get("/api/nodes").json()[0]["id"]
        month = 30 * DAY
        for path in (
            "/api/memory/history",
            f"/api/nodes/{node}/signals",
            "/api/deployments/r/metrics",
        ):
            body = client.get(path, params={"window": month}).json()
            assert body["step_seconds"] == 7200, path
            assert body["retention_seconds"] == month
            over = client.get(path, params={"window": month + 1})
            assert over.status_code == 422


def test_the_mcp_tools_take_the_window_the_routes_do():
    assert mcp_tools.HISTORY_WINDOW["maximum"] == mh.RETENTION_SECONDS
