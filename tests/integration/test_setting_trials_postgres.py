"""The setting trial's guards on PostgreSQL, where they are not the same as on SQLite.

``FOR UPDATE`` only does something here (SQLite has one writer at a time), and
the unique key is the one place two control planes can race for a node.
"""

from __future__ import annotations

import threading
import time

from spark_pulse.db import session_scope
from spark_pulse.tools import setting_trials as trials


def _record(trial_id, **over):
    return {
        "id": trial_id,
        "status": trials.RUNNING,
        "nodes": [
            {"node_id": "n1", "name": "spark-01", "original": 0, "applied": None}
        ],
        "deployment_id": "d1",
        "legs": [],
        "step": 0,
        "restore_owed": [],
        "started_at": trials._now(),
        "heartbeat_at": trials._now(),
        **over,
    }


def test_two_writers_never_turn_a_cancelled_trial_back_into_running(ha_env):
    with session_scope() as session:
        session.add(trials.TrialRow(id="t1", record=_record("t1")))
    stop = threading.Event()
    errors: list[BaseException] = []

    def beat():
        try:
            while not stop.is_set():
                trials._update(
                    "t1", heartbeat_at=trials._now(), step=3, legs=[{"x": 1}]
                )
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    writers = [threading.Thread(target=beat) for _ in range(4)]
    for w in writers:
        w.start()
    time.sleep(0.3)
    trials._update("t1", status=trials.CANCELLED, restore_owed=[])
    seen = trials.get_trial("t1")
    time.sleep(0.5)
    stop.set()
    for w in writers:
        w.join()
    after = trials.get_trial("t1")
    assert not errors
    assert after["status"] == trials.CANCELLED
    # Nothing the sampler wrote after the cancel got in.
    assert (
        after["step"] == seen["step"] and after["heartbeat_at"] == seen["heartbeat_at"]
    )


def test_six_starts_at_once_on_one_node_let_exactly_one_through(ha_env):
    results: list[object] = []
    start = threading.Barrier(6)

    def claim(i):
        start.wait()
        try:
            trials._claim(f"t{i}", ["node:n1", "run:d1"], _record(f"t{i}"))
            results.append("ok")
        except trials.TrialBusy as exc:
            results.append(exc)

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1
    assert sum(isinstance(r, trials.TrialBusy) for r in results) == 5
    # The five that lost left no record behind.
    assert len(trials.list_trials()) == 1


def test_a_finished_trial_that_owes_nothing_frees_the_node(ha_env):
    trials._claim("a", ["node:n1", "run:d1"], _record("a"))
    trials._update("a", status=trials.COMPLETED)
    trials._claim("b", ["node:n1", "run:d1"], _record("b"))
