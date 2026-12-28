"""The liveness refusal counts are touched by several checks at once."""

from __future__ import annotations

import threading

import spark_pulse.tools.backends.docker.lifecycle as lifecycle


def _run_threads(target, count):
    threads = [threading.Thread(target=target) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def test_concurrent_checks_of_one_run_lose_no_count():
    lifecycle._forget_refusals(keep=set())
    per_thread, workers = 2000, 8

    def count():
        for _ in range(per_thread):
            lifecycle._count_refusal("run-a")

    _run_threads(count, workers)
    assert lifecycle._count_refusal("run-a") == per_thread * workers + 1
    lifecycle._forget_refusals(keep=set())


def test_sweeping_the_counts_while_others_add_never_trips_the_dict():
    lifecycle._forget_refusals(keep=set())
    errors: list[BaseException] = []
    stop = threading.Event()

    def add():
        i = 0
        while not stop.is_set():
            lifecycle._count_refusal(f"run-{i % 500}")
            i += 1

    def sweep():
        try:
            for _ in range(3000):
                lifecycle._forget_refusals(keep={"run-1", "run-2"})
        except BaseException as exc:  # noqa: BLE001 — what this is about
            errors.append(exc)

    adders = [threading.Thread(target=add) for _ in range(4)]
    for t in adders:
        t.start()
    try:
        sweepers = [threading.Thread(target=sweep) for _ in range(2)]
        for t in sweepers:
            t.start()
        for t in sweepers:
            t.join()
    finally:
        stop.set()
        for t in adders:
            t.join()
    assert errors == []
    lifecycle._forget_refusals(keep=set())
