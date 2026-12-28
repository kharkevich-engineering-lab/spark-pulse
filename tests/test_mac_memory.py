"""What fits on a Mac: the GPU's working set, its runs and its pressure (#527)."""

from __future__ import annotations

import importlib
from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.mock.preflight import _real as preflight
from spark_pulse.tools import node_stats, recipe_fit
from spark_pulse.tools.docker import DEPLOYMENT_LABEL

gate = importlib.import_module("spark_pulse.tools.backends.docker.memory_gate")
docker_state = importlib.import_module("spark_pulse.tools.backends.docker.state")

GIB = 1024**3
MAC = "10.9.0.7"


def _stats(*, working_set=11 * GIB, in_use=1 * GIB, available=12 * GIB, level=1):
    stats = pb.NodeStats(
        memory=pb.MemoryStat(total_bytes=16 * GIB, available_bytes=available)
    )
    stats.mac_pressure.level = level
    gpu = stats.gpus.add(name="Apple M6")
    if working_set is not None:
        gpu.working_set_bytes = working_set
    if in_use is not None:
        gpu.memory_used_bytes = in_use
    return stats


def _service(stats, *runs):
    return SimpleNamespace(
        get_node_stats=lambda: stats,
        list_native=lambda: [
            SimpleNamespace(
                id=f"com.sparkpulse.run.{name}",
                name=name,
                labels={DEPLOYMENT_LABEL: name},
            )
            for name in runs
        ],
    )


# ── What a Mac's memory is ──────────────────────────────────────────────────


def test_the_total_is_what_the_gpu_may_use():
    memory = node_stats.node_memory(_service(_stats()))
    assert memory.model == node_stats.MEMORY_UNIFIED
    assert memory.total_bytes == 11 * GIB
    assert memory.free_bytes == 10 * GIB
    # macOS keeps 5 GiB for itself already.
    assert memory.reserve_bytes == 0
    assert memory.pressure == "normal"


def test_other_applications_bound_what_is_free():
    memory = node_stats.node_memory(_service(_stats(available=3 * GIB)))
    assert memory.free_bytes == 3 * GIB


def test_a_raised_limit_brings_the_reserve_back():
    memory = node_stats.node_memory(_service(_stats(working_set=15 * GIB)))
    assert memory.reserve_bytes == 3 * GIB


def test_an_unread_limit_is_unknown_and_not_the_whole_memory():
    memory = node_stats.node_memory(_service(_stats(working_set=None)))
    assert memory.total_bytes is None and memory.free_bytes is None


def test_two_runs_are_told_apart():
    stats = _stats()
    for name, held in (("sp-a", 2 * GIB), ("sp-b", 3 * GIB)):
        stats.processes.add(
            pid=1, container_id=f"com.sparkpulse.run.{name}", used_memory_bytes=held
        )
    stats.processes.add(pid=9, name="WindowServer", gpu_percent=3.0)
    service = _service(stats, "sp-a", "sp-b")
    assert node_stats.node_memory(service).held == {"sp-a": 2 * GIB, "sp-b": 3 * GIB}


def test_the_node_page_names_a_macs_run():
    stats = _stats()
    stats.processes.add(
        pid=1, container_id="com.sparkpulse.run.sp-a", used_memory_bytes=GIB
    )
    service = _service(stats, "sp-a")
    (row,) = node_stats.for_node("mini", services=lambda _n: service)["processes"]
    assert row["is_tracked"] and row["deployment"] == "sp-a"


# ── The pre-flight ──────────────────────────────────────────────────────────


def _check(entry, weights=None, listed=0, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(tools.models, "estimate_size", lambda *_a, **_k: listed)
    target = preflight.NodeTarget(id="m", label="mini", address=MAC)
    ctx = SimpleNamespace(
        plan={"model": "org/M-GGUF", "artifact": {"url": "x"}},
        model_rows={"m": {"bytes_expected": weights}},
    )
    (found,) = preflight._check_mac_memory(target, ctx, entry)
    return found


def _entry(**over):
    return {
        "total_bytes": 11 * GIB,
        "reserve_bytes": 0,
        "left_bytes": 10 * GIB,
        "holders": [],
        **over,
    }


def test_a_model_larger_than_the_gpu_may_use_is_blocked_before_a_download(
    monkeypatch,
):
    found = _check(_entry(), listed=20 * GIB, monkeypatch=monkeypatch)
    assert found.status == "fail"
    assert "20.0 GiB" in found.observed and "11.0 GiB" in found.observed


def test_a_second_run_is_judged_against_what_is_left():
    holder = {"id": "a", "name": "first", "bytes": 6 * GIB, "source": "measured"}
    entry = _entry(left_bytes=5 * GIB, holders=[holder])
    found = _check(entry, weights=7 * GIB)
    assert found.status == "fail"
    assert "5.0 GiB of the 11.0 GiB" in found.observed
    assert "run first holds 6.0 GiB" in found.observed
    assert _check(entry, weights=4 * GIB).status == "pass"


def test_what_a_run_was_seen_holding_outweighs_its_files():
    entry = _entry(claim_bytes=12 * GIB, claim_source="observed")
    found = _check(entry, weights=7 * GIB)
    assert found.status == "fail" and "seen holding" in found.observed


def test_the_files_are_only_a_floor():
    found = _check(_entry(), weights=7 * GIB)
    assert found.status == "pass"
    assert "at least 7.0 GiB" in found.observed and "context" in found.observed


@pytest.mark.parametrize("level", ["warning", "critical"])
def test_pressure_above_normal_is_a_warning(level):
    found = _check(_entry(pressure=level), weights=1 * GIB)
    assert found.status == "warn" and level in found.observed


def test_unknown_is_said_and_does_not_block(monkeypatch):
    assert _check(None, weights=1 * GIB).status == "warn"
    found = _check(_entry(), monkeypatch=monkeypatch)
    assert found.status == "pass" and "could not work out" in found.observed
    unread = {"id": "a", "name": "first", "bytes": None, "reason": "old agent"}
    assert _check(_entry(holders=[unread]), weights=GIB).status == "warn"


# ── The launch gate ─────────────────────────────────────────────────────────


#: What the gate asked the last ``_gate`` node to drop.
purges: list[tuple] = []


def _gate(monkeypatch, *levels, free=10 * GIB, claim=0):
    """Run the gate over one pressure reading per ask, the last one repeated."""
    readings, events, clock = list(levels), [], SimpleNamespace(now=0.0)
    purges.clear()

    def memory(_service):
        level = readings.pop(0) if len(readings) > 1 else readings[0]
        return node_stats.NodeMemory(
            model="unified", total_bytes=11 * GIB, free_bytes=free, pressure=level
        )

    def compact(*asked):
        purges.append(asked)
        return pb.MemoryCompaction(dropped_caches=True, via="helper")

    monkeypatch.setattr(tools.node_stats, "node_memory", memory)
    monkeypatch.setattr(gate.placement, "_load_records", lambda: [])
    monkeypatch.setattr(
        docker_state, "publish_event", lambda _t, _d, m="", _x=None: events.append(m)
    )
    plan = SimpleNamespace(
        deployment_id="new",
        rank_plans=[SimpleNamespace(node=MAC)],
        gpu_memory_utilization=None,
        intent_hash="",
        footprint_key="",
        memory_budget=[
            {
                "key": gate.placement._node_key(MAC),
                "claim_bytes": claim,
                "claim_source": "recipe",
            }
        ],
    )
    result = gate.wait_for_room(
        lambda _a: SimpleNamespace(compact_memory=compact),
        plan,
        30,
        labels=lambda _a: "mini",
        sleep=lambda s: setattr(clock, "now", clock.now + s),
        clock=lambda: clock.now,
    )
    return result, events, clock.now


def test_the_gate_waits_for_the_pressure_to_pass(monkeypatch):
    result, events, waited = _gate(monkeypatch, "critical", "critical", "warning")
    assert result is None and waited == 10.0
    assert len(events) == 1 and "critical memory pressure" in events[0]
    # The helper's `purge`, once, and never a compaction (#532).
    assert purges == [(True, False)]
    assert "dropped the page cache (via the helper)" in events[0]


def test_pressure_that_stays_critical_fails_the_start(monkeypatch):
    result, _events, _waited = _gate(monkeypatch, "critical")
    assert "mini is short of memory" in result


def test_at_warning_a_run_that_fits_starts_at_once(monkeypatch):
    result, events, waited = _gate(monkeypatch, "warning", claim=5 * GIB)
    assert result is None and waited == 0.0 and events == []
    result, _events, waited = _gate(monkeypatch, "warning", free=2 * GIB, claim=5 * GIB)
    assert "2.0 GiB is free" in result and waited == 30.0


def test_a_run_that_does_not_fit_drops_no_cache(monkeypatch):
    result, _events, _w = _gate(monkeypatch, "normal", free=2 * GIB, claim=5 * GIB)
    assert "5.0 GiB" in result and "2.0 GiB is free" in result
    assert purges == []  # what is free already counts the cache


# ── The Recipes page ────────────────────────────────────────────────────────

MINI = recipe_fit.FleetNode("m", "mini", "darwin/arm64", 11 * GIB)
SPARK = recipe_fit.FleetNode("s", "spark", "linux/arm64", 120 * GIB)
BOTH = recipe_fit.Variant("llama-cpp", "default", ("linux/arm64", "darwin/arm64"))
ON_MACS = recipe_fit.Variant("llama-cpp", "metal", ("darwin/arm64",))


def _fit(nodes, variant, need, **over):
    support = [{"engine": "llama-cpp", "supported": True, "enabled": True}]
    recipe = {"id": "r", "engine_support": support, **over}
    return recipe_fit.fit(recipe, nodes, [variant], need)


def test_a_recipe_too_large_for_the_mac_says_so():
    found = _fit([MINI], BOTH, 20 * GIB)
    assert found.verdict == recipe_fit.WONT_RUN
    assert found.reason.startswith("too large for this Mac's GPU memory: needs ~21 GB")


def test_the_node_with_a_build_and_the_room_decides():
    assert _fit([MINI, SPARK], BOTH, 20 * GIB).verdict == recipe_fit.RUNS
    # A Spark's memory is no room for an engine only a Mac has.
    assert _fit([MINI, SPARK], ON_MACS, 20 * GIB).verdict == recipe_fit.WONT_RUN


def test_a_mac_is_no_node_of_a_cluster_run():
    found = _fit([MINI, SPARK], BOTH, GIB, min_nodes=2)
    assert found.reason == "needs 2 nodes, 1 available"
    found = _fit([MINI], BOTH, GIB, min_nodes=2)
    assert found.reason == "needs 2 nodes that are not Macs"
