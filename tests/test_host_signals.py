"""Host pressure signals: PSI and the reclaim counters as an hour of samples.

The properties that matter are about absence. A counter that goes backwards is
a reboot and yields a gap, never a negative; a node that cannot be asked adds
no sample, never a zero; and the sampler's request carries the field mask that
keeps the agent from starting ``nvidia-smi``.
"""

from __future__ import annotations

import dataclasses
import threading
import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.app import create_app
from spark_pulse.tools import host_signals


def _stats(counters=None, some=None, full=None) -> pb.NodeStats:
    stats = pb.NodeStats()
    for name, value in (counters or {}).items():
        stats.vm_counters[name] = value
    if some is not None:
        stats.pressure.some.CopyFrom(pb.PsiLine(avg10=some, avg60=some / 2))
    if full is not None:
        stats.pressure.full.CopyFrom(pb.PsiLine(avg10=full, avg60=full / 2))
    return stats


class Service:
    def __init__(self, answers):
        self.answers = list(answers)
        self.includes: list[list[str]] = []

    def get_node_stats(self, include=(), **_):
        self.includes.append(list(include))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _sample(sampler, service, monkeypatch, node_id="n1", at=0.0):
    monkeypatch.setattr(host_signals, "_now", lambda: at)
    return sampler.sample_node(node_id, object(), lambda _node: service)


@pytest.fixture
def sampler():
    return host_signals.SignalSampler(interval=5.0, ring_size=720)


def test_rates_come_from_differencing_counters(sampler, monkeypatch):
    service = Service(
        [
            _stats(
                {"allocstall_normal": 10, "allocstall_movable": 5, "pgmajfault": 100}
            ),
            _stats(
                {"allocstall_normal": 40, "allocstall_movable": 5, "pgmajfault": 150}
            ),
        ]
    )
    _sample(sampler, service, monkeypatch, at=1000.0)
    second = _sample(sampler, service, monkeypatch, at=1010.0)

    # 30 stalls in 10 s is 180 a minute; 50 faults in 10 s is 5 a second.
    assert second.reclaim_stalls_per_minute == pytest.approx(180.0)
    assert second.major_faults_per_second == pytest.approx(5.0)
    assert second.counter_reset is False


def test_the_first_reading_has_no_rate(sampler, monkeypatch):
    first = _sample(sampler, Service([_stats({"oom_kill": 0})]), monkeypatch, at=1.0)
    assert first.reclaim_stalls_per_minute is None
    assert first.oom_kills_total == 0


def test_a_counter_reset_is_a_gap_not_a_negative_or_a_spike(sampler, monkeypatch):
    service = Service(
        [
            _stats({"compact_stall": 5000, "pswpin": 10}),
            _stats({"compact_stall": 3, "pswpin": 12}),
            _stats({"compact_stall": 9, "pswpin": 14}),
        ]
    )
    _sample(sampler, service, monkeypatch, at=0.0)
    reset = _sample(sampler, service, monkeypatch, at=5.0)
    after = _sample(sampler, service, monkeypatch, at=10.0)

    assert reset.counter_reset is True
    assert reset.compact_stalls_per_minute is None
    # The counter that did not go back keeps its rate.
    assert reset.swap_in_per_second == pytest.approx(0.4)
    # The next interval differences against the new baseline.
    assert after.counter_reset is False
    assert after.compact_stalls_per_minute == pytest.approx(72.0)


def test_a_missing_counter_has_no_rate(sampler, monkeypatch):
    service = Service([_stats({"pswpin": 1}), _stats({"pswpin": 3})])
    _sample(sampler, service, monkeypatch, at=0.0)
    second = _sample(sampler, service, monkeypatch, at=2.0)
    assert second.compact_stalls_per_minute is None
    assert second.reclaim_stalls_per_minute is None
    assert second.swap_in_per_second == pytest.approx(1.0)


def test_an_unreachable_node_adds_no_sample_and_says_why(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": 0}, some=1.0), RuntimeError("no agent")])
    _sample(sampler, service, monkeypatch, at=0.0)
    assert _sample(sampler, service, monkeypatch, at=5.0) is None

    shown = sampler.snapshot("n1")
    assert len(shown["series"]) == 1
    assert shown["available"] is False
    assert shown["reason"] == host_signals.REASON_UNREACHABLE
    assert "no agent" in shown["detail"]


def test_a_node_with_no_psi_says_why_and_keeps_its_counters(sampler, monkeypatch):
    service = Service([_stats({"compact_stall": 1})])
    reading = _sample(sampler, service, monkeypatch, at=0.0)

    assert reading.psi_some_avg10 is None
    shown = sampler.snapshot("n1")
    assert shown["available"] is False
    assert shown["reason"] == host_signals.REASON_NO_PSI
    assert "psi=0" in shown["detail"]
    assert len(shown["series"]) == 1


def test_a_node_with_psi_is_available_and_carries_both_lines(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": 0}, some=2.5, full=0.5)])
    _sample(sampler, service, monkeypatch, at=0.0)
    shown = sampler.snapshot("n1")
    assert shown["available"] is True and shown["reason"] is None
    assert shown["series"][0]["psi_some_avg10"] == 2.5
    assert shown["series"][0]["psi_full_avg10"] == 0.5
    assert shown["step_seconds"] is None and shown["started_at"] == sampler.started_at


def test_the_ring_holds_an_hour_and_no_more(monkeypatch):
    small = host_signals.SignalSampler(interval=5.0, ring_size=3)
    service = Service([_stats({"oom_kill": i}, some=1.0) for i in range(5)])
    for i in range(5):
        _sample(small, service, monkeypatch, at=float(i))
    assert [r["oom_kills_total"] for r in small.snapshot("n1")["series"]] == [2, 3, 4]
    assert host_signals.RING_SIZE == 720
    assert host_signals.SAMPLE_INTERVAL_SECONDS * host_signals.RING_SIZE == 3600


def test_the_window_trims_the_series(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": 0}, some=1.0) for _ in range(3)])
    for at in (100.0, 200.0, 300.0):
        _sample(sampler, service, monkeypatch, at=at)
    monkeypatch.setattr(host_signals, "_now", lambda: 310.0)
    assert len(sampler.snapshot("n1", window=60)["series"]) == 1
    assert len(sampler.snapshot("n1", window=3600)["series"]) == 3


def test_the_sampler_asks_for_proc_pressure_and_stalls_only(sampler, monkeypatch):
    """So the agent reads two files, asks the helper for its stalls and never
    forks nvidia-smi."""
    service = Service([_stats({"oom_kill": 0}, some=1.0)])
    _sample(sampler, service, monkeypatch, at=0.0)
    assert service.includes == [["proc_pressure", "stalls", "memory_guard"]]


def test_a_node_nobody_has_sampled_says_so(sampler):
    shown = sampler.snapshot("never")
    assert shown["available"] is False
    assert shown["reason"] == host_signals.REASON_NO_SAMPLE
    assert shown["series"] == []


def test_a_sweep_forgets_a_node_that_left_the_registry(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": 0}, some=1.0)])
    _sample(sampler, service, monkeypatch, node_id="gone", at=0.0)
    monkeypatch.setattr(tools.node_stats, "_registry_nodes", lambda: [])
    sampler.sample_once(services=lambda _n: service)
    assert sampler.snapshot("gone")["reason"] == host_signals.REASON_NO_SAMPLE


def test_a_restart_empties_the_series(monkeypatch):
    host_signals.stop_sampler()
    first = host_signals.get_sampler()
    service = Service([_stats({"oom_kill": 0}, some=1.0)])
    _sample(first, service, monkeypatch, at=0.0)
    host_signals.stop_sampler()
    assert host_signals.snapshot("n1")["series"] == []
    host_signals.stop_sampler()


def test_the_simulated_node_answers_the_mask_and_carries_a_sample():
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    stats = MockDockerService(MockDockerClient()).get_node_stats(["proc_pressure"])
    assert stats.HasField("pressure") and stats.pressure.some.avg10 > 0
    assert "oom_kill" in stats.vm_counters
    assert len(stats.gpus) == 0 and not stats.HasField("memory")


def test_an_empty_mask_adds_no_pressure_to_the_simulated_node():
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    stats = MockDockerService(MockDockerClient()).get_node_stats()
    assert not stats.HasField("pressure") and len(stats.vm_counters) == 0
    assert not any(u.startswith("pressure") for u in stats.unavailable)


def test_an_agent_that_ignores_the_mask_is_named_and_backed_off(sampler, monkeypatch):
    """A full answer to a masked ask is an old agent, never psi=0."""
    full = _stats({"oom_kill": 0})
    full.cpu_count = 20
    full.memory.total_bytes = 1
    service = Service([full, _stats({"oom_kill": 0}, some=1.0)])
    monkeypatch.setattr(host_signals, "_now", lambda: 1000.0)

    assert sampler.sample_node("n1", object(), lambda _n: service) is None
    shown = sampler.snapshot("n1")
    assert shown["reason"] == host_signals.REASON_AGENT_OLD
    assert "update it" in shown["detail"] and shown["series"] == []

    # Within the back-off the sweep does not ask again; after it, it does.
    from spark_pulse import tools as _tools

    class Rec:
        id = "n1"
        address = "a"
        is_control_plane = False
        ssh_user = ""

    monkeypatch.setattr(_tools.node_stats, "_registry_nodes", lambda: [Rec()])
    monkeypatch.setattr(host_signals, "_now", lambda: 1030.0)
    sampler.sample_once(services=lambda _n: service)
    assert len(service.includes) == 1
    monkeypatch.setattr(host_signals, "_now", lambda: 1061.0)
    sampler.sample_once(services=lambda _n: service)
    assert len(service.includes) == 2
    assert sampler.snapshot("n1")["available"] is True


def test_a_slow_node_delays_nobody_and_each_node_keeps_its_own_clock(monkeypatch):
    monkeypatch.setattr(host_signals, "CALL_TIMEOUT_SECONDS", 0.3)
    sampler = host_signals.SignalSampler(interval=5.0, ring_size=10)
    release = threading.Event()

    class Slow:
        def get_node_stats(self, include=(), **_):
            release.wait(5)
            return _stats({"oom_kill": 0}, some=1.0)

    fast = Service([_stats({"oom_kill": 0}, some=2.0)])

    class Rec:
        def __init__(self, id_):
            self.id = id_
            self.address = id_
            self.is_control_plane = False
            self.ssh_user = ""

    from spark_pulse import tools as _tools

    monkeypatch.setattr(
        _tools.node_stats, "_registry_nodes", lambda: [Rec("slow"), Rec("fast")]
    )
    services = {"slow": Slow(), "fast": fast}
    monkeypatch.setattr(_tools.node_stats, "_node_for", lambda rec: rec.id)

    began = time.monotonic()
    sampler.sample_once(services=lambda node: services[node])
    took = time.monotonic() - began

    try:
        assert took < 2.0
        assert len(sampler.snapshot("fast")["series"]) == 1
        slow = sampler.snapshot("slow")
        assert slow["reason"] == host_signals.REASON_NO_SAMPLE
        assert "slow to answer" in slow["detail"] and slow["series"] == []
        assert slow["reason"] != host_signals.REASON_UNREACHABLE
    finally:
        release.set()
        sampler.stop()


def test_since_returns_only_newer_readings(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": i}, some=1.0) for i in range(3)])
    for at in (100.0, 105.0, 110.0):
        _sample(sampler, service, monkeypatch, at=at)
    monkeypatch.setattr(host_signals, "_now", lambda: 111.0)
    shown = sampler.snapshot("n1", window=3600, since=105.0)
    assert [r["t"] for r in shown["series"]] == [110.0]
    assert sampler.snapshot("n1", since=110.0)["series"] == []


# ── The route ────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    # The lifespan must not start the background thread: the tests drive the
    # sweep themselves, so there is nothing to race.
    monkeypatch.setattr(host_signals, "start_sampler", lambda: None)
    host_signals.stop_sampler()
    with TestClient(create_app()) as client:
        yield client
    host_signals.stop_sampler()


def test_the_route_answers_the_triple_and_the_series(client):
    node_id = client.get("/api/nodes").json()[0]["id"]
    host_signals.get_sampler().sample_once()
    shown = client.get(f"/api/nodes/{node_id}/signals?window=600").json()
    assert shown["available"] is True
    assert {"available", "reason", "detail", "series", "started_at"} <= set(shown)
    assert shown["series"] and "psi_some_avg10" in shown["series"][-1]


def test_the_route_404s_an_unknown_node(client):
    assert client.get("/api/nodes/nope/signals").status_code == 404


def test_the_route_refuses_a_window_over_thirty_days(client):
    node_id = client.get("/api/nodes").json()[0]["id"]
    assert client.get(f"/api/nodes/{node_id}/signals?window=2592001").status_code == 422


def test_the_route_returns_only_what_is_newer_than_since(client):
    node_id = client.get("/api/nodes").json()[0]["id"]
    host_signals.get_sampler().sample_once()
    full = client.get(f"/api/nodes/{node_id}/signals").json()
    newest = full["series"][-1]["t"]
    after = client.get(f"/api/nodes/{node_id}/signals?since={newest}").json()
    assert after["series"] == [] and after["available"] is True


def test_a_bad_record_aborts_nothing_and_freezes_no_node(sampler, monkeypatch):
    from spark_pulse import tools as _tools

    class Rec:
        def __init__(self, id_):
            self.id = id_
            self.address = id_
            self.is_control_plane = False
            self.ssh_user = ""

    service = Service(
        [_stats({"oom_kill": 0}, some=1.0), _stats({"oom_kill": 0}, some=1.0)]
    )

    def node_for(rec):
        if rec.id == "bad":
            raise RuntimeError("cannot resolve")
        return rec.id

    monkeypatch.setattr(
        _tools.node_stats, "_registry_nodes", lambda: [Rec("bad"), Rec("good")]
    )
    monkeypatch.setattr(_tools.node_stats, "_node_for", node_for)
    sampler.sample_once(services=lambda _n: service)
    assert len(sampler.snapshot("good")["series"]) == 1
    assert sampler._inflight == set()
    # And the node is asked again on the next sweep rather than skipped.
    sampler.sample_once(services=lambda _n: service)
    assert len(sampler.snapshot("good")["series"]) == 2


def test_a_failed_submit_does_not_leave_the_node_marked_in_flight(sampler, monkeypatch):
    from spark_pulse import tools as _tools

    class Rec:
        id = "n1"
        address = "n1"
        is_control_plane = False
        ssh_user = ""

    class Broken:
        def submit(self, *a, **k):
            raise RuntimeError("pool is shut down")

    monkeypatch.setattr(_tools.node_stats, "_registry_nodes", lambda: [Rec()])
    monkeypatch.setattr(_tools.node_stats, "_node_for", lambda rec: rec.id)
    monkeypatch.setattr(sampler, "_pool_for", lambda n: Broken())
    sampler.sample_once(services=lambda _n: None)
    assert sampler._inflight == set()


def test_neither_file_readable_surfaces_the_agents_own_text(sampler, monkeypatch):
    stats = pb.NodeStats()
    stats.unavailable.append("pressure: /proc/pressure/memory is unreadable (gone)")
    stats.unavailable.append("reclaim: /proc/vmstat is unreadable (gone)")
    _sample(sampler, Service([stats]), monkeypatch, at=0.0)
    shown = sampler.snapshot("n1")
    assert shown["reason"] == host_signals.REASON_NO_DATA
    assert "/proc/vmstat is unreadable" in shown["detail"]
    assert "psi=0" not in shown["detail"]


def test_a_no_psi_profile_with_an_empty_mask_adds_no_unavailable_line(monkeypatch):
    import dataclasses

    from spark_pulse.mock import profiles
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    bare = dataclasses.replace(profiles.SPARK, pressure=None)
    monkeypatch.setattr(profiles, "profile_for", lambda _address: bare)
    service = MockDockerService(MockDockerClient())

    assert not any(
        u.startswith("pressure") for u in service.get_node_stats().unavailable
    )
    named = service.get_node_stats(["proc_pressure"])
    assert any(u.startswith("pressure") for u in named.unavailable)
    assert not named.HasField("pressure")


def test_a_silence_of_more_than_three_intervals_is_a_gap_with_no_rates(
    sampler, monkeypatch
):
    service = Service(
        [
            _stats({"pgmajfault": 0, "pswpin": 0}),
            _stats({"pgmajfault": 5000, "pswpin": 90}),
            _stats({"pgmajfault": 5010, "pswpin": 91}),
        ]
    )
    _sample(sampler, service, monkeypatch, at=0.0)
    after_gap = _sample(sampler, service, monkeypatch, at=16.0)  # > 3 x 5 s
    next_ = _sample(sampler, service, monkeypatch, at=21.0)

    assert after_gap.gap is True and after_gap.counter_reset is False
    assert after_gap.major_faults_per_second is None
    assert after_gap.swap_in_per_second is None
    assert next_.gap is False
    assert next_.major_faults_per_second == pytest.approx(2.0)


def test_a_reading_is_stamped_when_the_call_was_issued(sampler, monkeypatch):
    clock = iter([100.0, 107.0])
    monkeypatch.setattr(host_signals, "_now", lambda: next(clock))
    reading = sampler.sample_node(
        "n1", object(), lambda _n: Service([_stats({"oom_kill": 0}, some=1.0)])
    )
    assert reading.t == 100.0


def test_a_stopped_sampler_sweeps_nothing(sampler, monkeypatch):
    service = Service([_stats({"oom_kill": 0}, some=1.0)])
    from spark_pulse import tools as _tools

    monkeypatch.setattr(
        _tools.node_stats, "_registry_nodes", lambda: pytest.fail("asked")
    )
    sampler.stop()
    sampler.sample_once(services=lambda _n: service)
    assert sampler._pool is None


# -- Stalls from the helper's reclaim probe (#256) ---------------------------


def _stalled(reclaim_ns=0, compaction_ns=0, window=60, unavailable=None):
    stats = _stats({"oom_kill": 0}, some=1.0)
    if window:
        stats.stalls_window_seconds = window
        if reclaim_ns:
            stats.stalls.add(
                container_id="c1", kind="reclaim", count=2, total_ns=reclaim_ns
            )
        if compaction_ns:
            stats.stalls.add(
                container_id="", kind="compaction", count=1, total_ns=compaction_ns
            )
    if unavailable:
        stats.unavailable.append(f"stalls: {unavailable}")
    return stats


def test_stall_time_becomes_milliseconds_per_minute(sampler, monkeypatch):
    service = Service([_stalled(2_500_000_000, 40_000_000)])
    reading = _sample(sampler, service, monkeypatch, at=0.0)
    assert reading.reclaim_stall_ms_per_min == pytest.approx(2500.0)
    assert reading.compaction_stall_ms_per_min == pytest.approx(40.0)
    assert sampler.snapshot("n1")["stalls"] == {
        "available": True,
        "reason": None,
        "compaction": None,
        "degraded": None,
    }


def test_an_idle_node_whose_probe_answers_has_a_real_zero(sampler, monkeypatch):
    service = Service([_stalled()])
    reading = _sample(sampler, service, monkeypatch, at=0.0)
    assert reading.reclaim_stall_ms_per_min == 0.0
    assert reading.compaction_stall_ms_per_min == 0.0
    assert sampler.snapshot("n1")["stalls"]["available"] is True


def test_a_node_without_the_probe_has_no_stall_number_and_the_reason(
    sampler, monkeypatch
):
    service = Service([_stalled(window=0, unavailable="symbol x not found")])
    reading = _sample(sampler, service, monkeypatch, at=0.0)
    # Pressure still samples; the stall number is unknown, never a zero.
    assert reading.psi_some_avg10 == 1.0
    assert reading.reclaim_stall_ms_per_min is None
    assert reading.compaction_stall_ms_per_min is None
    shown = sampler.snapshot("n1")
    assert shown["available"] is True
    assert shown["stalls"]["available"] is False
    assert shown["stalls"]["reason"] == "symbol x not found"
    assert shown["series"][0]["reclaim_stall_ms_per_min"] is None


def test_an_agent_that_says_nothing_about_stalls_is_named(sampler, monkeypatch):
    service = Service([_stalled(window=0)])
    _sample(sampler, service, monkeypatch, at=0.0)
    shown = sampler.snapshot("n1")["stalls"]
    assert shown["available"] is False
    assert shown["reason"] == host_signals.STALLS_UNKNOWN
    assert sampler.snapshot("never")["stalls"]["available"] is False


def test_the_sampler_hands_the_agent_the_configured_event_threshold(
    sampler, monkeypatch
):
    from spark_pulse.config import config

    seen = []

    class Recording(Service):
        def get_node_stats(self, include=(), stall_event_ms=-1, **_):
            seen.append(stall_event_ms)
            return super().get_node_stats(include)

    monkeypatch.setattr(
        type(config), "memory_stall_event_ms", property(lambda self: 750)
    )
    _sample(sampler, Recording([_stalled()]), monkeypatch, at=0.0)
    assert seen == [750]


def test_simulation_answers_the_stall_series_for_a_node_with_the_helper(monkeypatch):
    from spark_pulse.mock import profiles
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    profiles.use("10.9.9.8", profiles.SPARK_WITH_HELPER)
    try:
        service = MockDockerService(MockDockerClient())
        service.address = "10.9.9.8"
        stats = service.get_node_stats(["proc_pressure", "stalls"])
    finally:
        profiles.reset()
    assert stats.stalls_window_seconds == 60
    kinds = {(s.container_id[:12], s.kind) for s in stats.stalls}
    assert ("5f0c1d2e3a4b", "reclaim") in kinds and ("", "compaction") in kinds
    reclaim, compaction = host_signals.stall_rates(stats)
    assert reclaim == pytest.approx(2450.0) and compaction == pytest.approx(3.0)
    assert host_signals.stalls_unavailable(stats) is None


def test_simulation_says_why_a_node_without_the_probe_has_no_stalls():
    from spark_pulse.mock import profiles
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    # A node with no helper at all, and one whose probe could not attach.
    bare = MockDockerService(MockDockerClient())
    bare.address = "10.9.9.7"
    stats = bare.get_node_stats(["stalls"])
    assert not stats.stalls and stats.stalls_window_seconds == 0
    assert any(u.startswith("stalls: ") for u in stats.unavailable)
    refused = dataclasses.replace(
        profiles.SPARK_WITH_HELPER,
        helper_ebpf=("ebpf.oom",),
        helper_unavailable=(("ebpf.reclaim", "this kernel has no BTF"),),
    )
    profiles.use("10.9.9.6", refused)
    try:
        service = MockDockerService(MockDockerClient())
        service.address = "10.9.9.6"
        stats = service.get_node_stats(["stalls"])
    finally:
        profiles.reset()
    assert "stalls: this kernel has no BTF" in stats.unavailable
    assert host_signals.stalls_unavailable(stats) == "this kernel has no BTF"
    # Without the mask the call is as it was: no stalls, no line about them.
    plain = bare.get_node_stats(["proc_pressure"])
    assert not any(u.startswith("stalls") for u in plain.unavailable)


def test_a_failed_sample_sets_the_stalls_reason_to_unreachable(sampler, monkeypatch):
    service = Service([_stalled(2_500_000_000), RuntimeError("agent gone")])
    _sample(sampler, service, monkeypatch, at=0.0)
    assert sampler.snapshot("n1")["stalls"]["available"] is True
    assert _sample(sampler, service, monkeypatch, at=5.0) is None
    shown = sampler.snapshot("n1")["stalls"]
    assert shown["available"] is False
    assert "could not be asked" in shown["reason"] and "agent gone" in shown["reason"]


def test_unmeasured_compaction_is_unknown_not_zero_beside_real_reclaim(
    sampler, monkeypatch
):
    stats = _stalled(2_000_000_000)
    stats.unavailable.append("stalls: compaction: not measured: would not attach")
    stats.unavailable.append("stalls: degraded: threshold failed 5 times")
    reading = _sample(sampler, Service([stats]), monkeypatch, at=0.0)
    assert reading.reclaim_stall_ms_per_min == pytest.approx(2000.0)
    assert reading.compaction_stall_ms_per_min is None
    shown = sampler.snapshot("n1")["stalls"]
    assert shown["available"] is True
    assert shown["compaction"] == "not measured: would not attach"
    assert shown["degraded"] == "threshold failed 5 times"


# -- The memory guard on each node ---------------------------------------------


def _guarded(state="watching", mode="warn", reason="", locked=True) -> pb.NodeStats:
    stats = _stats({"oom_kill": 0}, some=1.0)
    stats.memory_guard.CopyFrom(
        pb.MemoryGuard(mode=mode, state=state, reason=reason, locked=locked)
    )
    return stats


class Guarded(Service):
    """A node that also takes the typed command that sets the guard's mode."""

    def __init__(self, answers):
        super().__init__(answers)
        self.set_to: list[str] = []

    def set_memory_guard(self, mode, loading=None):
        self.set_to.append(mode)
        return pb.MemoryGuard(mode=mode, state="watching", locked=True)


def test_the_sampler_does_not_ask_the_stats_to_set_the_mode(sampler, monkeypatch):
    seen = []

    class Recording(Service):
        def get_node_stats(self, include=(), stall_event_ms=-1):
            seen.append(stall_event_ms)
            return super().get_node_stats(include)

    _sample(sampler, Recording([_guarded()]), monkeypatch, at=0.0)
    assert seen  # no keyword the agent's stats op does not have


def test_a_node_that_has_the_mode_is_not_written_to(sampler, monkeypatch):
    service = Guarded([_guarded(mode="warn"), _guarded(mode="warn")])
    _sample(sampler, service, monkeypatch, at=0.0)
    _sample(sampler, service, monkeypatch, at=5.0)
    assert service.set_to == []


def test_a_node_with_another_mode_is_told_once_by_a_typed_command(sampler, monkeypatch):
    from spark_pulse.config import config

    monkeypatch.setattr(type(config), "memory_guard", property(lambda self: "off"))
    service = Guarded([_guarded(mode="warn"), _guarded(mode="off", state="off")])
    _sample(sampler, service, monkeypatch, at=0.0)
    # What the command answered is what the page shows.
    assert sampler.snapshot("n1")["memory_guard"]["mode"] == "off"
    _sample(sampler, service, monkeypatch, at=5.0)
    assert service.set_to == ["off"]


def test_a_refused_command_is_tried_again_at_the_next_sample(sampler, monkeypatch):
    from spark_pulse.config import config

    monkeypatch.setattr(type(config), "memory_guard", property(lambda self: "off"))

    class Refusing(Guarded):
        def set_memory_guard(self, mode, loading=None):
            self.set_to.append(mode)
            raise RuntimeError("the node did not answer")

    service = Refusing([_guarded(mode="warn"), _guarded(mode="warn")])
    _sample(sampler, service, monkeypatch, at=0.0)
    _sample(sampler, service, monkeypatch, at=5.0)
    assert service.set_to == ["off", "off"]
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["mode"] == "warn"
    # The page says why, in the node's words.
    assert "did not take the mode 'off'" in shown["reason"]
    assert "the node did not answer" in shown["reason"]


def test_an_agent_that_answers_with_another_mode_is_said_to_have_refused(
    sampler, monkeypatch
):
    from spark_pulse.config import config

    monkeypatch.setattr(type(config), "memory_guard", property(lambda self: "stop"))
    monkeypatch.setattr(host_signals, "_loading_here", lambda node: [])

    class Older(Guarded):
        def set_memory_guard(self, mode, loading=None):
            self.set_to.append(mode)
            return pb.MemoryGuard(mode="warn", state="watching", locked=True)

    _sample(sampler, Older([_guarded(mode="warn")]), monkeypatch, at=0.0)
    shown = sampler.snapshot("n1")["memory_guard"]
    assert (shown["mode"], shown["wanted"]) == ("warn", "stop")
    assert "Settings asks for 'stop'" in shown["reason"]


def test_in_stop_mode_the_node_is_told_which_runs_are_loading_each_sample(
    sampler, monkeypatch
):
    from spark_pulse.config import config

    monkeypatch.setattr(type(config), "memory_guard", property(lambda self: "stop"))
    monkeypatch.setattr(host_signals, "_loading_here", lambda node: ["d1"])
    told = []

    class Counting(Guarded):
        def set_memory_guard(self, mode, loading=None):
            told.append((mode, loading))
            return pb.MemoryGuard(mode=mode, state="watching", locked=True)

    service = Counting([_guarded(mode="stop"), _guarded(mode="stop")])
    _sample(sampler, service, monkeypatch, at=0.0)
    _sample(sampler, service, monkeypatch, at=5.0)
    assert told == [("stop", ["d1"]), ("stop", ["d1"])]


def test_only_a_run_not_yet_seen_ready_is_loading(monkeypatch):
    from types import SimpleNamespace

    from spark_pulse import tools

    rows = [
        {"id": "starting", "status": "starting", "nodes": ["10.0.0.1"]},
        {"id": "ready", "status": "running", "ready_at": "t", "nodes": ["10.0.0.1"]},
        {"id": "other", "status": "starting", "nodes": ["10.0.0.9"]},
        {"id": "up", "status": "starting", "ready_at": "t", "nodes": ["10.0.0.1"]},
    ]
    monkeypatch.setattr(tools.deployment_records, "load", lambda: rows, raising=False)
    assert host_signals._loading_here(SimpleNamespace(address="10.0.0.1")) == [
        "starting"
    ]


def test_the_snapshot_says_what_the_nodes_guard_is_doing_and_how_old_that_is(
    sampler, monkeypatch
):
    _sample(sampler, Guarded([_guarded("warning")]), monkeypatch, at=100.0)
    monkeypatch.setattr(host_signals, "_now", lambda: 130.0)
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown == {
        "mode": "warn",
        "wanted": "warn",
        "state": "warning",
        "reason": None,
        "locked": True,
        "more_warns": 0,
        "last_warn_ms": None,
        "dropped": {"samples": 0, "verdicts": 0, "events": 0},
        "age_seconds": 30.0,
        "last_known": False,
    }


def test_a_node_that_cannot_be_asked_keeps_its_last_state_and_says_it_is_old(
    sampler, monkeypatch
):
    _sample(sampler, Guarded([_guarded()]), monkeypatch, at=100.0)
    _sample(sampler, Service([OSError("unreachable")]), monkeypatch, at=200.0)
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["state"] == "watching"
    assert shown["last_known"] is True
    assert shown["age_seconds"] >= 0


def test_an_agent_with_no_guard_is_not_watched_and_is_never_called_off(
    sampler, monkeypatch
):
    _sample(sampler, Guarded([_guarded()]), monkeypatch, at=0.0)
    _sample(sampler, Service([_stats({"oom_kill": 0}, some=1.0)]), monkeypatch, at=5.0)
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["state"] == "agent_old"
    assert "update the agent" in shown["reason"]
    assert shown["mode"] is None


def test_a_guard_that_is_not_running_is_not_an_agent_that_is_too_old(
    sampler, monkeypatch
):
    why = "this agent's memory guard is not running"

    class NoGuard(Guarded):
        def set_memory_guard(self, mode, loading=None):
            raise RuntimeError(why)

    _sample(
        sampler,
        NoGuard(
            [_guarded("not_running", reason="started none", locked=False, mode="")]
        ),
        monkeypatch,
        at=0.0,
    )
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["state"] == "not_running"
    assert why in shown["reason"]
    assert shown["mode"] is None


def test_the_warns_counted_since_and_the_records_dropped_reach_the_page(
    sampler, monkeypatch
):
    fact = _guarded("warning")
    fact.memory_guard.more_warns = 4
    fact.memory_guard.last_warn_unix_ms = 1_700_000_000_000
    fact.memory_guard.dropped_samples = 7
    fact.memory_guard.dropped_events = 2
    _sample(sampler, Guarded([fact]), monkeypatch, at=0.0)
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["more_warns"] == 4
    assert shown["last_warn_ms"] == 1_700_000_000_000
    assert shown["dropped"] == {"samples": 7, "verdicts": 0, "events": 2}


def test_a_guard_that_cannot_watch_says_why(sampler, monkeypatch):
    why = "this kernel has no memory pressure information (PSI)"
    _sample(
        sampler,
        Guarded([_guarded("unsupported", reason=why, locked=False)]),
        monkeypatch,
        at=0.0,
    )
    shown = sampler.snapshot("n1")["memory_guard"]
    assert shown["state"] == "unsupported"
    assert shown["reason"] == why


def test_a_node_never_asked_has_no_guard_state(sampler):
    assert sampler.snapshot("never")["memory_guard"] is None


def test_simulation_keeps_the_mode_a_node_was_given_and_a_mac_reports_it_too():
    from spark_pulse.mock import docker as mock_docker
    from spark_pulse.mock import profiles
    from spark_pulse.mock.docker import MockDockerClient, MockDockerService

    service = MockDockerService(MockDockerClient())
    service.address = "10.9.9.7"
    try:
        assert service.get_node_stats(["memory_guard"]).memory_guard.mode == "warn"
        set_to = service.set_memory_guard("off")
        assert (set_to.mode, set_to.state) == ("off", "off")
        again = service.get_node_stats(["memory_guard"])
        assert (again.memory_guard.mode, again.memory_guard.state) == ("off", "off")
        service.set_memory_guard("warn")
        assert service.get_node_stats(["memory_guard"]).memory_guard.state == "watching"
        # Not asked for, not answered; a mode the agent has not got is refused.
        assert not service.get_node_stats(["proc_pressure"]).HasField("memory_guard")
        with pytest.raises(RuntimeError, match="no guard mode"):
            service.set_memory_guard("freeze")
        # A Mac keeps its mode like any node, and cannot watch.
        profiles.use("10.9.9.7", profiles.MAC_MINI_M6)
        service.set_memory_guard("off")
        fact = service.get_node_stats(["memory_guard"]).memory_guard
        assert (fact.mode, fact.state) == ("off", "unsupported")
        assert "not read on this platform" in fact.reason
    finally:
        profiles.reset()
        mock_docker._GUARD_MODES.pop("10.9.9.7", None)
