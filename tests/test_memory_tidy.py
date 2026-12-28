"""Tidy a node's memory by hand, and when a run needs it (memory_tidy, compaction)."""

from __future__ import annotations

import dataclasses
import importlib
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import spark_pulse.tools  # noqa: F401
from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.errors import NodeOperationError
from spark_pulse.app import create_app
from spark_pulse.mock import node_registry as mock_registry
from spark_pulse.mock import profiles
from spark_pulse.tools import memory_shape
from spark_pulse.tools.backends.docker import compaction, state
from spark_pulse.tools.events import EventType

tidy_module = importlib.import_module("spark_pulse.tools.memory_tidy")

#: Zone Normal of a node on which an engine could not start: 17.6 GB free, one
#: block of 1 MiB and nothing larger.
BROKEN = (
    "Node 0, zone   Normal  76914 110422 122007  85562  48876  23079  11310"
    "   4580      1      0      0      0      0      0\n"
)
#: Fragmented (under half of 2 MiB+), yet with plenty of 1 MiB+ blocks.
FRAGMENTED = (
    "Node 0, zone   Normal   2000   2000   2000   2000   2000   2000   2000"
    "   2000   2000   1000     10      0      0      0\n"
)


@pytest.fixture(autouse=True)
def clean():
    mock_registry.reset()
    tidy_module._running.clear()
    yield
    mock_registry.reset()
    tidy_module._running.clear()


@pytest.fixture
def client():
    return TestClient(create_app())


def _node(label):
    return next(n for n in mock_registry.list_nodes() if n.label == label)


def _use(address, **changes):
    profiles.use(address, dataclasses.replace(profiles.SPARK, **changes))


class TestByHand:
    def test_it_tidies_a_node_and_says_what_changed(self, client):
        node = _node("spark-02")
        _use(node.address, buddyinfo=BROKEN)
        answer = client.post(f"/api/nodes/{node.id}/memory/tidy").json()
        assert answer["status"] == "tidied"
        assert answer["via"] == "sudo"
        assert "dropped the page cache and compacted" in answer["did"]
        assert answer["before"]["unbroken_percent"] < 1
        assert answer["after"]["unbroken_percent"] > 90
        assert answer["after"]["unbroken_bytes"] > answer["before"]["unbroken_bytes"]
        assert (
            abs(answer["after"]["free_bytes"] - answer["before"]["free_bytes"])
            < 64 * 1024 * 1024
        )
        assert answer["seconds"] >= 0
        assert answer["runs"] == []

    def test_the_helper_is_the_path_when_it_runs(self, client):
        node = _node("spark-02")
        profiles.use(node.address, profiles.SPARK_WITH_HELPER)
        answer = client.post(f"/api/nodes/{node.id}/memory/tidy").json()
        assert answer["status"] == "tidied" and answer["via"] == "helper"

    def test_the_node_reads_better_afterwards(self, client):
        node = _node("spark-02")
        _use(node.address, buddyinfo=BROKEN)
        service = tools.node_service.NodeServices()(tools.helper._node_ref(node))
        assert tidy_module.read_shape(service)["no_unbroken_block"] is True
        client.post(f"/api/nodes/{node.id}/memory/tidy")
        assert tidy_module.read_shape(service)["no_unbroken_block"] is False

    def test_the_event_is_in_the_log(self, client):
        from spark_pulse.tools import event_log

        node = _node("spark-02")
        client.post(f"/api/nodes/{node.id}/memory/tidy")
        events = [
            e
            for e in event_log.history(node.id)["events"]
            if e["type"] == EventType.NODE_MEMORY_TIDIED.value
        ]
        assert events and "tidied memory" in events[0]["message"]

    def test_a_run_on_the_node_is_named_so_the_caller_can_say_what_it_costs(
        self, client
    ):
        peer = _node("spark-02")
        with patch.object(tools.placement, "runs_on", return_value=["qwen"]):
            answer = client.post(f"/api/nodes/{peer.id}/memory/tidy").json()
        assert answer["runs"] == ["qwen"]

    def test_one_at_a_time_per_node(self, client):
        node = _node("spark-02")
        tidy_module._running.add(node.id)
        response = client.post(f"/api/nodes/{node.id}/memory/tidy")
        assert response.status_code == 409
        other = client.post(f"/api/nodes/{_node('spark-01').id}/memory/tidy")
        assert other.status_code == 200

    def test_the_lock_is_released_after_a_failure(self, client):
        node = _node("spark-02")
        with patch.object(tidy_module, "_service", side_effect=RuntimeError("boom")):
            assert (
                client.post(f"/api/nodes/{node.id}/memory/tidy").json()["status"]
                == "failed"
            )
        assert client.post(f"/api/nodes/{node.id}/memory/tidy").status_code == 200

    def test_two_at_once_one_is_refused(self):
        node = SimpleNamespace(id="n1", name="n1", address="10.0.0.9")
        gate, entered = threading.Event(), threading.Event()

        class Slow:
            def compact_memory(self, *a, **k):
                entered.set()
                gate.wait(5)
                return pb.MemoryCompaction(
                    dropped_caches=True, compacted=True, via="helper"
                )

        results = []
        with patch.object(tidy_module, "_service", return_value=Slow()):
            t = threading.Thread(target=lambda: results.append(tidy_module.tidy(node)))
            t.start()
            assert entered.wait(5)
            with pytest.raises(tidy_module.TidyBusy):
                tidy_module.tidy(node)
            gate.set()
            t.join(5)
        assert results[0]["status"] == "tidied"

    def test_a_mac_is_not_offered(self, client):
        node = _node("spark-02")
        with patch.object(tools.node_facts, "is_mac", return_value=True):
            response = client.post(f"/api/nodes/{node.id}/memory/tidy")
        assert response.status_code == 400

    def test_an_unknown_node_is_404(self, client):
        assert client.post("/api/nodes/nope/memory/tidy").status_code == 404


class TestWhenItDoesNotWork:
    def _tidy(self, service):
        node = SimpleNamespace(id="n1", name="spark-02", address="10.0.0.9")
        with patch.object(tidy_module, "_service", return_value=service):
            return tidy_module.tidy(node)

    def test_an_agent_too_old_to_know_the_op_is_told_to_update(self):
        class Old:
            def compact_memory(self, *a, **k):
                raise NodeOperationError("n1", "UnknownOp", "command carries no op")

        answer = self._tidy(Old())
        assert answer["status"] == "failed"
        assert "too old" in answer["detail"] and "update" in answer["detail"]

    def test_a_helper_that_goes_quiet_is_not_confirmed_rather_than_failed(self):
        class Quiet:
            def compact_memory(self, *a, **k):
                return pb.MemoryCompaction(via="unknown")

        answer = self._tidy(Quiet())
        assert answer["status"] == "not_confirmed"
        assert "may have happened" in answer["detail"]

    def test_neither_path_is_a_failure_that_says_what_to_do(self):
        class Nothing:
            def compact_memory(self, *a, **k):
                return pb.MemoryCompaction(
                    via="none", detail="drop_caches: sudo rule missing; reinstall"
                )

        answer = self._tidy(Nothing())
        assert answer["status"] == "failed"
        assert "helper" in answer["detail"]

    def test_a_node_that_cannot_be_asked_is_an_answer_not_an_error(self):
        class Gone:
            def compact_memory(self, *a, **k):
                raise TimeoutError("timed out")

        answer = self._tidy(Gone())
        assert answer["status"] == "failed"
        assert "could not be asked" in answer["detail"]

    def test_the_deadline_is_handed_to_the_agent_call(self):
        seen = {}

        class Spy:
            def compact_memory(self, drop, compact, timeout=None):
                seen["timeout"] = timeout
                return pb.MemoryCompaction(
                    dropped_caches=True, compacted=True, via="sudo"
                )

        self._tidy(Spy())
        assert seen["timeout"] == tidy_module.DEADLINE_SECONDS


def _plan(*addresses):
    return SimpleNamespace(
        deployment_id="d1",
        rank_plans=[SimpleNamespace(node=a) for a in addresses],
    )


class TestBeforeARunStarts:
    """compaction.compact_nodes: a node another run is on is tidied only for no_unbroken_block."""

    def _run(self, shape, *, busy=True, before=False, beside=True):
        asked = []
        events = []

        class Service:
            def compact_memory(self, drop):
                asked.append(drop)
                return pb.MemoryCompaction(
                    dropped_caches=True, compacted=True, via="helper"
                )

        key = compaction.placement._node_key("10.0.0.2")
        with patch.object(
            state, "publish_event", lambda t, d, m, meta=None: events.append((m, meta))
        ):
            outcomes = compaction.compact_nodes(
                lambda address: Service(),
                _plan("10.0.0.2"),
                {key} if busy else set(),
                lambda a: "spark-02",
                before=before,
                beside=beside,
                read_shape=lambda service: shape,
            )
        return outcomes, asked, events

    def test_an_occupied_node_with_no_unbroken_block_is_tidied_and_the_event_says_why(
        self,
    ):
        outcomes, asked, events = self._run({"no_unbroken_block": True})
        assert outcomes == [{"node": "10.0.0.2", "status": "compacted"}]
        assert asked == [True]
        message, meta = events[0]
        assert "tidied beside another run" in message
        assert "no block of 1 MiB or more" in message
        assert meta["reason"] == "no_unbroken_block"

    def test_a_merely_fragmented_occupied_node_is_left_alone(self):
        outcomes, asked, events = self._run(
            {"no_unbroken_block": False, "unbroken_percent": 30.0}
        )
        assert asked == []
        assert outcomes == []  # compact_before_launch is off: nothing to say

    def test_it_is_left_alone_with_compact_before_launch_on_and_says_so(self):
        outcomes, asked, events = self._run({"no_unbroken_block": False}, before=True)
        assert asked == []
        assert outcomes == [{"node": "10.0.0.2", "status": "skipped"}]
        assert "another run is on this node" in events[0][0]

    def test_with_the_setting_off_an_occupied_node_is_never_tidied(self):
        _, asked, _ = self._run({"no_unbroken_block": True}, beside=False)
        assert asked == []

    def test_a_shape_that_could_not_be_read_is_not_a_reason(self):
        _, asked, _ = self._run(None)
        assert asked == []

    def test_a_node_nothing_else_is_on_follows_compact_before_launch_alone(self):
        _, asked, _ = self._run({"no_unbroken_block": True}, busy=False, before=False)
        assert asked == []
        _, asked, _ = self._run({"no_unbroken_block": False}, busy=False, before=True)
        assert asked == [True]

    def test_a_failing_tidy_never_fails_the_run(self):
        class Broken:
            def compact_memory(self, drop):
                raise RuntimeError("down")

        key = compaction.placement._node_key("10.0.0.2")
        with patch.object(state, "publish_event"):
            outcomes = compaction.compact_nodes(
                lambda a: Broken(),
                _plan("10.0.0.2"),
                {key},
                lambda a: "spark-02",
                before=False,
                beside=True,
                read_shape=lambda s: {"no_unbroken_block": True},
            )
        assert outcomes == [{"node": "10.0.0.2", "status": "failed"}]

    def test_the_shape_is_read_fresh_at_that_moment_through_the_agent(self):
        node = _node("spark-02")
        _use(node.address, buddyinfo=BROKEN)
        service = tools.node_service.NodeServices()(tools.helper._node_ref(node))
        assert tidy_module.read_shape(service)["no_unbroken_block"] is True
        _use(node.address, buddyinfo=FRAGMENTED)
        shape = tidy_module.read_shape(service)
        assert shape["no_unbroken_block"] is False


def test_the_simulated_tidy_folds_small_blocks_and_keeps_free_memory():
    text = memory_shape.fold(BROKEN, 4096)
    before = memory_shape.unbroken_of(4096, memory_shape.parse_buddyinfo(BROKEN))
    after = memory_shape.unbroken_of(4096, memory_shape.parse_buddyinfo(text))
    assert after["unbroken_percent"] > before["unbroken_percent"]
    assert abs(after["free_bytes"] - before["free_bytes"]) < 64 * 1024 * 1024
