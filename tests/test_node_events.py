"""Node events: the durable timeline of what a node's host reported (#254).

The agent's ring stamps one ``seq`` and one ``boot_epoch`` on every event; the
control plane holds one cursor per node and stores each event once. These
tests drive that over the simulated agent's own ring (``emit_host_event``),
which follows the real one's cursor, epoch and gap rules.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import helper_pb2
from spark_pulse.app import create_app
from spark_pulse.mock import docker as mock_docker
from spark_pulse.mock import node_service as mock_node_service
from spark_pulse.mock import profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import node_events

#: Events are stamped near now, because anything older than the retention
#: window is not kept.
BASE_MS = int(time.time() * 1000)


@pytest.fixture(autouse=True)
def _fresh():
    mock_node_service.reset()
    # The control node's simulated service is shared by the whole process.
    shared = mock_docker._get_service()
    shared.restart_host_ring()
    shared.restart_helper()
    node_events.stop_sampler()
    node_events._last_sweep = 0.0
    node_events._forgotten.clear()
    node_events._negative.clear()
    node_events._hung.clear()
    yield
    node_events.stop_sampler()


def _service(address: str = "10.0.0.5") -> MockDockerService:
    service = MockDockerService()
    service.address = address
    return service


def _answer(events, next_seq, epoch=7, gap=False, source_epoch=None) -> pb.HostEvents:
    """An agent answer. Each event carries its source's identity; by default a
    source whose epoch follows the agent's, so two agent epochs are two sources.
    Pass ``source_epoch`` to say it is the same source read again."""
    answer = pb.HostEvents(next_seq=next_seq, boot_epoch=epoch, gap=gap)
    for seq, kind in events:
        stamped = answer.events.add(
            seq=seq,
            source="helper",
            source_epoch=epoch if source_epoch is None else source_epoch,
            source_seq=seq,
        )
        stamped.event.CopyFrom(
            helper_pb2.HostEvent(
                kind=kind,
                source="helper",
                time_unix_ms=BASE_MS + seq,
                pid=100 + seq,
                comm="python3",
            )
        )
    return answer


def _kinds(node_id: str) -> list[str]:
    return [e["kind"] for e in node_events.history(node_id)["events"]]


# ── The store ────────────────────────────────────────────────────────────────


def test_an_answer_is_stored_once_and_moves_the_cursor():
    node_events.record("n1", _answer([(1, "gpu.xid"), (2, "mem.oom_kill")], 2))
    assert node_events.cursor_of("n1") == (7, 2)
    shown = node_events.history("n1")
    assert [e["kind"] for e in shown["events"]] == ["mem.oom_kill", "gpu.xid"]
    assert shown["total"] == 2
    first = shown["events"][1]
    assert first["pid"] == 101 and first["comm"] == "python3"
    assert first["source"] == "helper" and first["gap"] is False


def test_an_answer_seen_twice_does_not_duplicate():
    answer = _answer([(1, "gpu.xid"), (2, "gpu.xid")], 2)
    assert node_events.record("n1", answer) == 2
    assert node_events.record("n1", answer) == 0
    assert node_events.history("n1")["total"] == 2


def test_a_new_epoch_starts_over_without_dropping_or_repeating():
    node_events.record("n1", _answer([(1, "a"), (2, "b")], 2, epoch=7))
    # The agent restarted: its ring is epoch 8 and its seqs are 1 again.
    node_events.record("n1", _answer([(1, "c")], 1, epoch=8))
    assert node_events.cursor_of("n1") == (8, 1)
    # The agent's restart with a position held is a gap, said in the timeline.
    assert _kinds("n1") == ["c", "gap", "b", "a"]
    # ... and the same answer again is still stored once.
    node_events.record("n1", _answer([(1, "c")], 1, epoch=8))
    assert node_events.history("n1")["total"] == 4


def test_a_gap_is_a_row_and_is_not_hidden():
    node_events.record("n1", _answer([(5, "gpu.xid")], 5, gap=True))
    shown = node_events.history("n1")["events"]
    assert [e["gap"] for e in shown] == [False, True]
    assert shown[1]["kind"] == node_events.GAP_KIND
    # A filtered read is about one kind and leaves the marker out.
    assert [e["kind"] for e in node_events.history("n1", kind="gpu.xid")["events"]] == [
        "gpu.xid"
    ]


def test_container_events_carry_the_run_they_belong_to():
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"
    node_events.record("n1", answer, {"abcdef123456": "run-9"})
    assert node_events.history("n1")["events"][0]["run_id"] == "run-9"


def test_each_node_has_its_own_cursor_and_timeline():
    node_events.record("n1", _answer([(1, "a")], 1))
    node_events.record("n2", _answer([(1, "b")], 1))
    assert _kinds("n1") == ["a"] and _kinds("n2") == ["b"]


def test_retention_holds_at_the_cap_per_node(monkeypatch):
    monkeypatch.setattr(node_events, "MAX_PER_NODE", 5)
    node_events.record("n1", _answer([(i, f"k{i}") for i in range(1, 9)], 8))
    shown = node_events.history("n1")
    assert shown["total"] == 5
    assert [e["kind"] for e in shown["events"]] == ["k8", "k7", "k6", "k5", "k4"]
    node_events.record("n2", _answer([(1, "x")], 1))
    assert node_events.history("n2")["total"] == 1, "another node is untouched"


def test_the_real_cap_is_a_thousand_rows():
    assert node_events.MAX_PER_NODE == 1000
    node_events.record("n1", _answer([(i, "k") for i in range(1, 1011)], 1010))
    assert node_events.history("n1", limit=1000)["total"] == 1000


def test_retention_drops_rows_older_than_thirty_days(monkeypatch):
    now = BASE_MS / 1000
    monkeypatch.setattr(node_events, "_now", lambda: now)
    node_events.record("n1", _answer([(1, "old")], 1))
    later = now + (node_events.RETENTION_DAYS * 86400) + 10
    assert node_events.sweep(later) == 1
    assert node_events.history("n1")["total"] == 0
    # The cursor outlives its rows, so a quiet month does not replay a ring.
    assert node_events.cursor_of("n1") == (7, 1)


def test_an_event_older_than_retention_is_not_stored(monkeypatch):
    monkeypatch.setattr(node_events, "_now", lambda: BASE_MS / 1000 + 40 * 86400)
    node_events.record("n1", _answer([(1, "ancient")], 1))
    assert node_events.history("n1")["total"] == 0
    assert node_events.cursor_of("n1") == (7, 1)


def test_the_age_sweep_runs_at_most_every_interval(monkeypatch):
    calls = []
    monkeypatch.setattr(node_events, "sweep", lambda now=None: calls.append(now) or 0)
    node_events.sweep_if_due(1000.0)
    node_events.sweep_if_due(1001.0)
    node_events.sweep_if_due(1000.0 + node_events.AGE_SWEEP_INTERVAL + 1)
    assert len(calls) == 2


def test_a_failed_write_is_swallowed_and_moves_nothing(monkeypatch):
    node_events.record("n1", _answer([(1, "a")], 1))

    def broken(*_a, **_k):
        raise RuntimeError("database is locked")

    real = node_events.session_scope
    monkeypatch.setattr(node_events, "session_scope", broken)
    assert node_events.record("n1", _answer([(2, "b")], 2)) == -1
    monkeypatch.setattr(node_events, "session_scope", real)
    assert node_events.cursor_of("n1") == (7, 1)
    # The next poll asks for seq 2 again and gets it.
    node_events.record("n1", _answer([(2, "b")], 2))
    assert _kinds("n1") == ["b", "a"]


def test_history_pages_backwards_by_row_id():
    node_events.record("n1", _answer([(i, f"k{i}") for i in range(1, 6)], 5))
    first = node_events.history("n1", limit=2)
    assert [e["kind"] for e in first["events"]] == ["k5", "k4"]
    second = node_events.history("n1", limit=2, before_id=first["next_before_id"])
    assert [e["kind"] for e in second["events"]] == ["k3", "k2"]
    last = node_events.history("n1", limit=2, before_id=second["next_before_id"])
    assert [e["kind"] for e in last["events"]] == ["k1"]
    assert last["next_before_id"] is None, "the last page names no next one"


def test_a_page_says_how_many_events_are_newer_than_it():
    node_events.record("n1", _answer([(i, f"k{i}") for i in range(1, 6)], 5))
    first = node_events.history("n1", limit=2)
    second = node_events.history("n1", limit=2, before_id=first["next_before_id"])
    assert (first["offset"], second["offset"]) == (0, 2)
    # New arrivals move an older page down the list, not its rows.
    node_events.record("n1", _answer([(6, "k6")], 6))
    again = node_events.history("n1", limit=2, before_id=first["next_before_id"])
    assert again["events"] == second["events"]
    assert (again["offset"], again["total"]) == (3, 6)


def _searchable_node() -> None:
    answer = _answer(
        [(1, "gpu.throttle"), (2, "net.rdma_reg_mr_failed"), (3, "gpu.throttle")], 3
    )
    answer.events[0].event.detail["reasons"] = "sw_power_cap"
    answer.events[1].event.container_id = "21b15b01371a"
    answer.events[2].event.detail["reasons"] = "sw_thermal_slowdown"
    node_events.record("n1", answer)


@pytest.mark.parametrize(
    "q, seqs",
    [
        ("reasons=sw_power_cap", [1]),
        ("THROTTLE thermal", [3]),
        ("throttle", [3, 1]),
        ("21b15b", [2]),
        ("rdma registration failed", [2]),
        ("102", [2]),
        ("sw_power_cap thermal", []),
        ("100%", []),
        ("  ", [3, 2, 1]),
    ],
)
def test_a_search_finds_the_events_holding_every_word(q, seqs):
    _searchable_node()
    found = node_events.history("n1", q=q)
    assert [e["seq"] for e in found["events"]] == seqs
    assert found["total"] == len(seqs)


def test_a_search_covers_every_stored_event_and_is_paged():
    _searchable_node()
    first = node_events.history("n1", limit=1, q="throttle")
    assert ([e["seq"] for e in first["events"]], first["total"]) == ([3], 2)
    last = node_events.history(
        "n1", limit=1, q="throttle", before_id=first["next_before_id"]
    )
    assert [e["seq"] for e in last["events"]] == [1]
    assert (last["offset"], last["next_before_id"]) == (1, None)


def test_a_gap_is_found_by_what_the_page_says_of_it():
    node_events.record("n1", _answer([(1, "gpu.xid")], 1, epoch=7))
    node_events.record("n1", _answer([(1, "gpu.xid")], 1, epoch=8))
    found = node_events.history("n1", q="missed agent restarted")
    assert [e["gap"] for e in found["events"]] == [True]


def test_events_in_the_same_millisecond_are_not_skipped_by_paging():
    # A timestamp cursor would drop siblings; the id has no ties.
    answer = _answer([(i, f"k{i}") for i in range(1, 5)], 4)
    for stamped in answer.events:
        stamped.event.time_unix_ms = BASE_MS
    node_events.record("n1", answer)
    seen, cursor = [], None
    while True:
        page = node_events.history("n1", limit=1, before_id=cursor)
        seen += [e["kind"] for e in page["events"]]
        cursor = page["next_before_id"]
        if cursor is None:
            break
    assert seen == ["k4", "k3", "k2", "k1"]


def test_the_same_source_event_read_again_by_a_new_agent_is_stored_once():
    node_events.record("n1", _answer([(1, "a"), (2, "b")], 2, epoch=7, source_epoch=5))
    # A restarted agent: new boot epoch, new seqs, the helper's same events.
    node_events.record("n1", _answer([(1, "a"), (2, "b")], 2, epoch=8, source_epoch=5))
    assert node_events.cursor_of("n1") == (8, 2)
    real = [e for e in node_events.history("n1")["events"] if not e["gap"]]
    assert [e["kind"] for e in real] == ["b", "a"]


def test_moving_to_a_new_agent_epoch_while_holding_a_position_is_a_gap():
    node_events.record("n1", _answer([(1, "a")], 1, epoch=7))
    node_events.record("n1", _answer([(1, "b")], 1, epoch=8))
    gaps = [e for e in node_events.history("n1")["events"] if e["gap"]]
    assert len(gaps) == 1
    # A first poll under a new epoch with nothing held is not a restart.
    node_events.record("n2", _answer([(1, "a")], 1, epoch=8))
    assert not any(e["gap"] for e in node_events.history("n2")["events"])


def test_an_answer_that_is_both_a_gap_and_a_restart_stores_one_gap_row():
    node_events.record("n1", _answer([(1, "a")], 1, epoch=7))
    node_events.record("n1", _answer([(1, "b")], 1, epoch=8, gap=True))
    assert len([e for e in node_events.history("n1")["events"] if e["gap"]]) == 1


def test_forgetting_a_node_takes_its_timeline_and_cursor():
    node_events.record("n1", _answer([(1, "a")], 1))
    node_events.forget("n1")
    assert node_events.history("n1")["total"] == 0
    assert node_events.cursor_of("n1") == (0, 0)


def test_the_table_is_part_of_the_portable_schema():
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    from spark_pulse import db

    for name in ("node_events", "node_event_cursors"):
        statement = str(
            CreateTable(db.Base.metadata.tables[name]).compile(
                dialect=postgresql.dialect()
            )
        )
        assert "AUTOINCREMENT" not in statement.upper()
        assert "BIGINT" in statement.upper()


# ── The poller, against the simulated agent's ring ───────────────────────────


def _poll(sampler, service, node_id="n1"):
    return sampler.poll_node(node_id, object(), lambda _node: service)


def test_an_event_put_in_the_agents_ring_appears_within_one_poll():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("gpu.xid", pid=42, comm="VLLM::Engine", severity=3)
    assert _poll(sampler, service) == 1
    event = node_events.history("n1")["events"][0]
    assert (event["kind"], event["pid"], event["comm"]) == (
        "gpu.xid",
        42,
        "VLLM::Engine",
    )
    assert sampler.status("n1")["reachable"] is True


def test_polling_twice_does_not_duplicate():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    service.emit_host_event("b")
    assert _poll(sampler, service) == 2
    assert _poll(sampler, service) == 0
    service.emit_host_event("c")
    assert _poll(sampler, service) == 1
    assert _kinds("n1") == ["c", "b", "a"]


def test_the_cursor_survives_a_control_plane_restart():
    service = _service()
    service.emit_host_event("a")
    _poll(node_events.EventSampler(), service)
    service.emit_host_event("b")
    # A new sampler is a new process: nothing in memory, the cursor in the table.
    assert _poll(node_events.EventSampler(), service) == 1
    assert _kinds("n1") == ["b", "a"]


def test_an_agent_restart_neither_drops_nor_repeats():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    service.emit_host_event("b")
    _poll(sampler, service)
    service.restart_host_ring()
    service.emit_host_event("c")
    _poll(sampler, service)
    real = [e["kind"] for e in node_events.history("n1")["events"] if not e["gap"]]
    assert real == ["c", "b", "a"]
    _poll(sampler, service)
    assert len(node_events.history("n1")["events"]) == 4  # three events, one gap


def test_an_agent_restart_that_reads_the_helpers_ring_again_stores_nothing_twice():
    """The simulated helper's ring is the helper's: the agent's restart does
    not empty it, so the new agent is handed the same events again."""
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    service.emit_host_event("b")
    _poll(sampler, service)
    service.restart_host_ring()
    assert service.helper_ring, "the helper's ring survives the agent's restart"
    _poll(sampler, service)
    real = [e["kind"] for e in node_events.history("n1")["events"] if not e["gap"]]
    assert real == ["b", "a"]


def test_a_helper_restart_is_a_gap_and_changes_nothing_about_the_cursor():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    _poll(sampler, service)
    held = node_events.cursor_of("n1")
    service.restart_helper()
    service.emit_host_event("b")
    _poll(sampler, service)
    shown = node_events.history("n1")["events"]
    assert [e["kind"] for e in shown if not e["gap"]] == ["b", "a"]
    assert any(e["gap"] for e in shown)
    assert node_events.cursor_of("n1")[0] == held[0], "the agent's epoch is unchanged"


def test_a_gap_is_still_reported_after_a_failed_store(monkeypatch):
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    _poll(sampler, service)
    service.restart_helper()
    service.emit_host_event("b")
    real = node_events.session_scope

    def broken(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(node_events, "session_scope", broken)
    _poll(sampler, service)
    monkeypatch.setattr(node_events, "session_scope", real)
    _poll(sampler, service)
    shown = node_events.history("n1")["events"]
    assert any(e["gap"] for e in shown), "the retry was told about the gap again"
    assert [e["kind"] for e in shown if not e["gap"]] == ["b", "a"]
    # ... and once stored, it is not reported again.
    _poll(sampler, service)
    assert len([e for e in node_events.history("n1")["events"] if e["gap"]]) == 1


def test_a_ring_that_overflowed_between_polls_stores_a_gap(monkeypatch):
    service, sampler = _service(), node_events.EventSampler()
    service.host_ring_capacity = 3
    service.emit_host_event("a")
    _poll(sampler, service)
    for kind in ("b", "c", "d", "e", "f"):
        service.emit_host_event(kind)
    _poll(sampler, service)
    shown = node_events.history("n1")["events"]
    assert shown[0]["kind"] == "f"
    assert any(e["gap"] for e in shown)
    assert not any(e["gap"] for e in node_events.history("n1", kind="a")["events"])


def test_a_node_that_cannot_be_asked_stores_nothing_and_says_so():
    class Silent:
        def get_host_events(self, *_a):
            raise TimeoutError("no agent connected")

    sampler = node_events.EventSampler()
    assert sampler.poll_node("n1", object(), lambda _n: Silent()) == 0
    assert node_events.history("n1")["total"] == 0
    status = sampler.status("n1")
    assert status["reachable"] is False and status["reason"] == "unreachable"
    assert "no agent connected" in status["detail"]


def test_an_agent_too_old_for_the_op_is_not_asked_again_at_once(monkeypatch):
    class Old:
        asked = 0

        def get_host_events(self, *_a):
            Old.asked += 1
            raise RuntimeError("command carries no op")

    sampler = node_events.EventSampler()
    sampler.poll_node("n1", object(), lambda _n: Old())
    assert sampler.status("n1")["reason"] == "agent_old"
    assert sampler._backoff["n1"] > node_events._now()


def test_a_node_not_yet_polled_is_unknown_not_empty():
    status = node_events.EventSampler().status("n1")
    assert status["reachable"] is None and status["reason"] == "no_poll"


def test_a_write_that_fails_leaves_the_cursor_to_ask_again(monkeypatch):
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    real = node_events.session_scope

    def broken(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(node_events, "session_scope", broken)
    assert _poll(sampler, service) == 0
    status = sampler.status("n1")
    assert status["reason"] == "store_failed" and status["reachable"] is True
    monkeypatch.setattr(node_events, "session_scope", real)
    assert _poll(sampler, service) == 1
    assert sampler.status("n1")["reason"] is None
    assert _kinds("n1") == ["a"]


def test_a_full_page_is_followed_by_the_next(monkeypatch):
    monkeypatch.setattr(node_events, "PAGE", 2)
    service, sampler = _service(), node_events.EventSampler()
    for kind in "abcde":
        service.emit_host_event(kind)
    assert _poll(sampler, service) == 5
    assert _kinds("n1") == ["e", "d", "c", "b", "a"]


def test_a_container_event_is_attributed_to_its_run():
    class Container:
        def __init__(self):
            self.id = "abcdef123456ffff"
            self.name = "vllm"
            self.labels = {"spark-pulse.deployment": "run-9"}

    service, sampler = _service(), node_events.EventSampler()
    service.list_managed_containers = lambda: [Container()]
    service.emit_host_event("mem.oom_kill", container_id="abcdef123456ffff")
    _poll(sampler, service)
    assert node_events.history("n1")["events"][0]["run_id"] == "run-9"


def test_the_sweep_polls_every_registered_node_through_the_switch():
    sampler = node_events.EventSampler()
    records = tools.node_stats._registry_nodes()
    assert records
    resolve = tools.node_service.NodeServices()
    service = resolve(tools.node_stats._node_for(records[0]))
    service.emit_host_event("gpu.xid")
    sampler.poll_once()
    assert node_events.history(records[0].id)["total"] == 1


def test_the_profile_feeds_the_ring():
    profiles.use(
        "10.9.9.9",
        profiles.replace(
            profiles.SPARK,
            host_events=({"kind": "gpu.xid", "pid": 7}, {"kind": "mem.oom_kill"}),
        ),
    )
    try:
        answer = _service("10.9.9.9").get_host_events()
    finally:
        profiles.reset()
    assert [e.event.kind for e in answer.events] == ["gpu.xid", "mem.oom_kill"]
    assert answer.events[0].event.pid == 7


# ── The route ────────────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(node_events, "start_sampler", lambda: None)
    with TestClient(create_app()) as client:
        yield client


def test_the_route_answers_events_and_reachability(client):
    node = client.get("/api/nodes").json()[0]
    service = tools.node_service.NodeServices()(
        tools.node_stats._node_for(tools.node_registry.get_node(node["id"]))
    )
    service.emit_host_event("mem.oom_kill", pid=9, comm="python3")
    node_events.get_sampler().poll_once()
    shown = client.get(f"/api/nodes/{node['id']}/events").json()
    assert shown["reachable"] is True
    assert shown["total"] == 1 and shown["events"][0]["kind"] == "mem.oom_kill"
    assert {"id", "seq", "boot_epoch", "kind", "timestamp", "gap"} <= set(
        shown["events"][0]
    )


def test_the_route_filters_and_limits(client):
    node = client.get("/api/nodes").json()[0]
    node_events.record(node["id"], _answer([(1, "gpu.xid"), (2, "mem.oom_kill")], 2))
    only = client.get(f"/api/nodes/{node['id']}/events?kind=gpu.xid").json()
    assert [e["kind"] for e in only["events"]] == ["gpu.xid"]
    one = client.get(f"/api/nodes/{node['id']}/events?limit=1").json()
    assert len(one["events"]) == 1 and one["total"] == 2
    found = client.get(f"/api/nodes/{node['id']}/events?q=oom").json()
    assert [e["kind"] for e in found["events"]] == ["mem.oom_kill"]
    too_long = client.get(f"/api/nodes/{node['id']}/events?q={'x' * 201}")
    assert too_long.status_code == 422


def test_the_route_pages_by_id(client):
    node = client.get("/api/nodes").json()[0]
    node_events.record(node["id"], _answer([(i, f"k{i}") for i in range(1, 5)], 4))
    first = client.get(f"/api/nodes/{node['id']}/events?limit=2").json()
    assert first["next_before_id"] is not None
    second = client.get(
        f"/api/nodes/{node['id']}/events?limit=2&before_id={first['next_before_id']}"
    ).json()
    assert [e["kind"] for e in second["events"]] == ["k2", "k1"]
    assert second["next_before_id"] is None


def test_removing_a_node_forgets_its_events(client):
    peer = client.get("/api/nodes").json()[1]
    node_events.record(peer["id"], _answer([(1, "a")], 1))
    assert node_events.cursor_of(peer["id"]) != (0, 0)
    assert client.delete(f"/api/nodes/{peer['id']}").status_code == 200
    assert node_events.history(peer["id"])["total"] == 0
    assert node_events.cursor_of(peer["id"]) == (0, 0)


def test_removing_a_node_drops_its_metric_history(client):
    peer = client.get("/api/nodes").json()[1]["id"]
    recorders = [
        module.get_sampler().history
        for module in (tools.usage_history, tools.host_signals)
    ]
    for recorder in recorders:
        recorder.add(peer, {"t": time.time() - 600, "cpu": 1.0})
        recorder.flush()
        assert recorder.series(peer, 3600, 60)
    assert client.delete(f"/api/nodes/{peer}").status_code == 200
    assert [r.series(peer, 3600, 60) for r in recorders] == [[], []]


def test_the_route_says_not_reachable_rather_than_no_events(client):
    node = client.get("/api/nodes").json()[0]

    class Silent:
        def get_host_events(self, *_a):
            raise TimeoutError("unreachable")

    node_events.get_sampler().poll_node(node["id"], object(), lambda _n: Silent())
    shown = client.get(f"/api/nodes/{node['id']}/events").json()
    assert shown["events"] == [] and shown["reachable"] is False


def test_the_route_404s_an_unknown_node_and_refuses_a_huge_limit(client):
    assert client.get("/api/nodes/nope/events").status_code == 404
    node = client.get("/api/nodes").json()[0]
    assert client.get(f"/api/nodes/{node['id']}/events?limit=99999").status_code == 422


# ── A gap is an event, with a reason (round two) ─────────────────────────────


def _gaps(node_id: str = "n1") -> list[dict]:
    return [e for e in node_events.history(node_id)["events"] if e["gap"]]


def _break_store(monkeypatch):
    real = node_events.session_scope

    def broken(*_a, **_k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(node_events, "session_scope", broken)
    return lambda: monkeypatch.setattr(node_events, "session_scope", real)


def test_a_gap_only_answer_survives_a_failed_store(monkeypatch):
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    _poll(sampler, service)
    service.restart_helper()  # the helper lost its ring; nothing new in it
    restore = _break_store(monkeypatch)
    _poll(sampler, service)
    restore()
    _poll(sampler, service)
    gaps = _gaps()
    assert len(gaps) == 1, "the answer was only a gap, and it was read again"
    assert gaps[0]["detail"]["reason"] == "source_restart"
    # Once stored it is acknowledged: not reported again.
    _poll(sampler, service)
    assert len(_gaps()) == 1


def test_two_gaps_in_a_row_are_two_rows():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_host_event("a")
    _poll(sampler, service)
    service.restart_helper()
    _poll(sampler, service)
    service.restart_helper()
    _poll(sampler, service)
    assert [g["detail"]["reason"] for g in _gaps()] == ["source_restart"] * 2


def test_gap_rows_say_why():
    node_events.record("n1", _answer([(5, "x")], 5, gap=True))
    node_events.record("n1", _answer([(1, "y")], 1, epoch=8))
    reasons = [g["detail"]["reason"] for g in _gaps()]
    assert reasons == ["agent_restart", "overflow"]


def test_a_wrapped_source_read_again_after_an_agent_restart_stores_nothing_twice():
    def wrapped(epoch):
        answer = pb.HostEvents(next_seq=3, boot_epoch=epoch)
        for i, source_seq in enumerate((4, 7, 9), start=1):
            stamped = answer.events.add(
                seq=i, source="helper", source_epoch=5, source_seq=source_seq
            )
            stamped.event.CopyFrom(
                helper_pb2.HostEvent(
                    kind=f"k{source_seq}", source="helper", time_unix_ms=BASE_MS
                )
            )
        return answer

    node_events.record("n1", wrapped(7))
    node_events.record("n1", wrapped(8))
    real = [e["kind"] for e in node_events.history("n1")["events"] if not e["gap"]]
    assert sorted(real) == ["k4", "k7", "k9"]


def test_an_unresolved_run_is_resolved_on_read_and_then_kept():
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"
    node_events.record("n1", answer)  # no owner known at ingest
    assert node_events.history("n1")["events"][0]["run_id"] == ""
    owners = {"abcdef123456": "run-3"}
    shown = node_events.history("n1", owners_of=lambda: owners)
    assert shown["events"][0]["run_id"] == "run-3"
    # Kept: the container may be gone by the next read.
    assert node_events.history("n1")["events"][0]["run_id"] == "run-3"


def test_a_failing_attribution_leaves_the_read_intact():
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"
    node_events.record("n1", answer)

    def boom():
        raise RuntimeError("node unreachable")

    shown = node_events.history("n1", owners_of=boom)
    assert shown["events"][0]["run_id"] == ""


# ── Third review: in-flight, retention, positionless sources ─────────────────


def test_a_node_whose_record_failed_to_resolve_is_polled_on_the_next_sweep(monkeypatch):
    sampler = node_events.EventSampler()
    records = tools.node_stats._registry_nodes()
    node_id = records[0].id
    real = tools.node_stats._node_for
    calls = {"n": 0}

    def flaky(record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("cannot resolve")
        return real(record)

    monkeypatch.setattr(tools.node_stats, "_node_for", flaky)
    sampler.poll_once()
    assert node_id not in sampler._inflight, "a failed resolve leaves nothing in flight"
    service = tools.node_service.NodeServices()(real(records[0]))
    service.emit_host_event("gpu.xid")
    sampler.poll_once()
    assert node_events.history(node_id)["total"] == 1


def _wrapped(epoch: int, positions=(4, 7, 9)):
    answer = pb.HostEvents(next_seq=len(positions), boot_epoch=epoch)
    for i, source_seq in enumerate(positions, start=1):
        stamped = answer.events.add(
            seq=i, source="helper", source_epoch=5, source_seq=source_seq
        )
        stamped.event.CopyFrom(
            helper_pb2.HostEvent(
                kind=f"k{source_seq}", source="helper", time_unix_ms=BASE_MS
            )
        )
    return answer


def test_trimming_does_not_let_a_re_read_event_back_in(monkeypatch):
    monkeypatch.setattr(node_events, "MAX_PER_NODE", 2)
    node_events.record("n1", _wrapped(7))
    assert node_events.history("n1")["total"] == 2, "the oldest row was trimmed"
    # An agent restart reads the helper's ring again, from the start.
    node_events.record("n1", _wrapped(8))
    kinds = sorted(
        e["kind"] for e in node_events.history("n1")["events"] if not e["gap"]
    )
    assert "k4" not in kinds, "k4 was trimmed and stayed out"
    assert kinds.count("k9") == 1 and kinds.count("k7") <= 1


def test_marks_survive_a_forgotten_row_and_go_with_the_node():
    node_events.record("n1", _wrapped(7))
    with node_events.session_scope() as db:
        db.query(node_events.NodeEventRow).delete()
    assert node_events.record("n1", _wrapped(8)) == 1  # only the agent_restart gap
    node_events.forget("n1")
    node_events._forgotten.pop("n1", None)  # re-added to the registry
    assert node_events.record("n1", _wrapped(7)) == 3


def test_a_source_without_positions_is_matched_on_content_after_a_restart():
    def positionless(epoch):
        answer = pb.HostEvents(next_seq=1, boot_epoch=epoch)
        stamped = answer.events.add(seq=1, source="legacy")
        stamped.event.CopyFrom(
            helper_pb2.HostEvent(
                kind="gpu.xid", source="legacy", time_unix_ms=BASE_MS, pid=42
            )
        )
        return answer

    node_events.record("n1", positionless(7))
    node_events.record("n1", positionless(8))
    real = [e for e in node_events.history("n1")["events"] if not e["gap"]]
    assert len(real) == 1


def test_the_read_says_the_oldest_id_still_held(monkeypatch):
    monkeypatch.setattr(node_events, "MAX_PER_NODE", 2)
    node_events.record("n1", _wrapped(7))
    shown = node_events.history("n1")
    assert shown["oldest_id"] == min(e["id"] for e in shown["events"])
    assert node_events.history("none")["oldest_id"] is None


# ── Fourth review ────────────────────────────────────────────────────────────


def test_an_agent_too_old_to_report_is_not_an_empty_timeline():
    class Old:
        def get_host_events(self, *_a):
            raise RuntimeError("command carries no op")

    sampler = node_events.EventSampler()
    sampler.poll_node("n1", object(), lambda _n: Old())
    status = sampler.status("n1")
    # A reason is a code the page words itself; no free text for it.
    assert status["reason"] == "agent_old" and status["detail"] is None
    assert status["reachable"] is not True or status["reason"] == "agent_old"


@pytest.mark.parametrize("ms", [0, -5, 10**18, 253_402_300_800_000])
def test_an_event_time_no_calendar_holds_falls_back_to_when_it_was_stored(ms):
    answer = _answer([(1, "x")], 1)
    answer.events[0].event.time_unix_ms = ms
    node_events.record("n1", answer)
    shown = node_events.history("n1")["events"]
    assert shown, "an unusable time does not hide the event"
    frame = shown[0]
    assert abs(frame["time_unix_ms"] - int(time.time() * 1000)) < 60_000
    assert frame["timestamp"].startswith("20")


def test_a_late_answer_for_a_removed_node_is_dropped():
    node_events.record("n1", _answer([(1, "a")], 1))
    node_events.forget("n1")
    assert node_events.record("n1", _answer([(2, "b")], 2)) == node_events.FORGOTTEN
    assert node_events.history("n1")["total"] == 0
    assert node_events.cursor_of("n1") == (0, 0)


def test_attribution_is_asked_with_no_session_open(monkeypatch):
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"
    node_events.record("n1", answer)
    opened = {"n": 0}
    real = node_events.session_scope

    from contextlib import contextmanager

    @contextmanager
    def counting(*a, **k):
        opened["n"] += 1
        try:
            with real(*a, **k) as db:
                yield db
        finally:
            opened["n"] -= 1

    monkeypatch.setattr(node_events, "session_scope", counting)
    seen = {}

    def owners():
        seen["open_during_rpc"] = opened["n"]
        return {"abcdef123456": "run-3"}

    node_events.history("n1", owners_of=owners)
    assert seen["open_during_rpc"] == 0


# ── Fifth review ─────────────────────────────────────────────────────────────


def _oom_row():
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"
    node_events.record("n1", answer)


def test_a_node_that_hangs_does_not_hang_the_read(monkeypatch):
    import threading

    monkeypatch.setattr(node_events, "ATTRIBUTION_TIMEOUT_SECONDS", 0.2)
    node_events._negative.clear()
    _oom_row()
    release = threading.Event()

    def hangs():
        release.wait(5)
        return {}

    began = time.monotonic()
    shown = node_events.history("n1", owners_of=hangs)
    release.set()
    assert time.monotonic() - began < 2
    assert shown["events"][0]["run_id"] == ""


def test_a_container_no_run_claimed_is_not_asked_about_again_for_a_while():
    node_events._negative.clear()
    _oom_row()
    asked = {"n": 0}

    def owners():
        asked["n"] += 1
        return {}

    node_events.history("n1", owners_of=owners)
    node_events.history("n1", owners_of=owners)
    assert asked["n"] == 1
    # After the lifetime passes it is asked again.
    for key in list(node_events._negative):
        node_events._negative[key] = 0.0
    node_events.history("n1", owners_of=owners)
    assert asked["n"] == 2


def test_an_unreachable_node_is_not_asked_for_labels(monkeypatch):
    from types import SimpleNamespace

    node_events._negative.clear()
    _oom_row()
    sampler = node_events.get_sampler()
    sampler._set_status("n1", (node_events.REASON_UNREACHABLE, "down"))
    called = {"n": 0}
    monkeypatch.setattr(
        tools.node_stats, "_owners", lambda *_a: called.update(n=called["n"] + 1)
    )
    node = SimpleNamespace(
        id="n1", address="10.0.0.5", is_control_plane=False, ssh_user=""
    )
    shown = node_events.snapshot("n1", node=node)
    assert called["n"] == 0
    assert shown["reason"] == node_events.REASON_UNREACHABLE
    assert shown["events"]


def test_a_resolve_that_raises_is_classified_like_any_other_failure():
    sampler = node_events.EventSampler()

    def resolve(_node):
        raise RuntimeError("no route to host")

    sampler.poll_node("n1", object(), resolve)
    status = sampler.status("n1")
    assert status["reason"] == node_events.REASON_UNREACHABLE
    assert "no route" in status["detail"]


def test_a_node_removed_during_a_sweep_stays_removed():
    sampler = node_events.EventSampler()
    node_events.record("n1", _answer([(1, "a")], 1))
    sampler._set_status("n1", None)
    node_events.forget("n1")
    assert node_events._forgotten["n1"] == node_events._forget_generation
    # A late answer, and a registry listing read before the removal, change nothing.
    assert node_events.record("n1", _answer([(2, "b")], 2)) == node_events.FORGOTTEN
    assert node_events.history("n1")["total"] == 0


def test_forgetting_a_node_clears_what_the_sampler_remembers():
    sampler = node_events.get_sampler()
    sampler._set_status("n1", (node_events.REASON_UNREACHABLE, "down"))
    node_events.forget("n1")
    assert sampler.status("n1")["reason"] == node_events.REASON_NO_POLL


def test_ids_are_never_reused_after_the_newest_rows_are_deleted():
    node_events.record("n1", _answer([(1, "a"), (2, "b")], 2))
    newest = node_events.history("n1")["events"][0]["id"]
    with node_events.session_scope() as db:
        db.query(node_events.NodeEventRow).delete()
    node_events.record("n1", _answer([(3, "c")], 3, source_epoch=99))
    assert node_events.history("n1")["events"][0]["id"] > newest


def test_the_table_asks_sqlite_for_ids_that_never_restart():
    table = node_events.NodeEventRow.__table__
    assert table.dialect_options["sqlite"]["autoincrement"] is True


# ── Sixth review ─────────────────────────────────────────────────────────────


def test_reasons_are_codes_and_only_an_unreachable_node_has_free_text():
    sampler = node_events.EventSampler()
    assert sampler.status("n1") == {
        "reachable": None,
        "reason": "no_poll",
        "detail": None,
        "sources": [],
    }
    sampler._set_status("n1", ("store_failed", "words"))
    assert sampler.status("n1")["detail"] is None
    sampler._set_status("n1", ("unreachable", "connection refused"))
    assert sampler.status("n1")["detail"] == "connection refused"


def test_a_failed_listing_is_not_unclaimed():
    node_events._negative.clear()
    node_events._hung.clear()
    _oom_row()

    def fails():
        raise RuntimeError("docker is down")

    def returns_none():
        return None

    for owners in (fails, returns_none):
        shown = node_events.history("n1", owners_of=owners)
        assert shown["events"][0]["run_id"] == ""
        assert not node_events._negative, "nothing was remembered as unclaimed"
        node_events._hung.clear()
    # A listing that worked and found nothing is an answer.
    node_events.history("n1", owners_of=lambda: {})
    assert node_events._negative


def test_the_run_a_container_was_created_for_is_known_after_it_is_gone():
    node_events._negative.clear()
    node_events.note_container("abcdef123456789", "run-7")
    _oom_row()
    # No listing at all (the container is removed, the node unreachable).
    shown = node_events.history("n1", owners_of=None)
    assert shown["events"][0]["run_id"] == "run-7"
    assert node_events.runs_of(["abcdef123456ffff"]) == {"abcdef123456": "run-7"}


def test_ingest_uses_the_note_before_the_listing():
    node_events.note_container("abcdef123456", "run-8")
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"

    class Service:
        def list_managed_containers(self):
            raise RuntimeError("down")

    owners = node_events._owners_for(Service(), answer)
    assert owners == {"abcdef123456": "run-8"}


def test_a_failed_listing_at_ingest_stores_no_run():
    answer = _answer([(1, "mem.oom_kill")], 1)
    answer.events[0].event.container_id = "abcdef123456789"

    class Service:
        def list_managed_containers(self):
            raise RuntimeError("down")

    assert node_events._owners_for(Service(), answer) == {}


def test_the_negative_cache_is_bounded_and_forgotten_with_the_node(monkeypatch):
    node_events._negative.clear()
    monkeypatch.setattr(node_events, "NEGATIVE_MAX", 3)
    for i in range(6):
        node_events._remember_unclaimed("n1", f"c{i}", 100.0 + i)
    assert len(node_events._negative) == 3
    node_events._remember_unclaimed("n2", "x", 200.0)
    node_events.forget("n1")
    assert all(k[0] != "n1" for k in node_events._negative)


def test_a_node_that_hung_is_not_asked_again_until_its_backoff_ends(monkeypatch):
    import threading

    monkeypatch.setattr(node_events, "ATTRIBUTION_TIMEOUT_SECONDS", 0.1)
    node_events._negative.clear()
    node_events._hung.clear()
    _oom_row()
    release = threading.Event()
    calls = {"n": 0}

    def hangs():
        calls["n"] += 1
        release.wait(3)
        return {}

    node_events.history("n1", owners_of=hangs)
    node_events.history("n1", owners_of=hangs)
    release.set()
    assert calls["n"] == 1, "the second read did not wait on the same node again"


# ── Seventh review ───────────────────────────────────────────────────────────


def test_an_agent_restart_is_a_gap_even_from_a_cursor_of_zero():
    node_events.record("n1", _answer([], 0, epoch=7))
    assert node_events.cursor_of("n1") == (7, 0)
    node_events.record("n1", _answer([(1, "a")], 1, epoch=8))
    assert [g["detail"]["reason"] for g in _gaps()] == ["agent_restart"]


def test_a_dropped_answer_for_a_removed_node_leaves_its_status_alone():
    sampler = node_events.EventSampler()
    node_events.forget("n1")
    sampler._set_status("n1", None)

    class Service:
        def get_host_events(self, *_a):
            return _answer([(1, "a")], 1)

    assert sampler.poll_node("n1", object(), lambda _n: Service()) == 0
    assert sampler.status("n1")["reachable"] is True, "not store_failed"
    assert node_events.history("n1")["total"] == 0


def test_a_removed_node_absent_from_the_registry_and_idle_is_pruned(monkeypatch):
    sampler = node_events.EventSampler()
    node_events.forget("ghost")
    assert "ghost" in node_events._forgotten
    sampler.poll_once()
    assert "ghost" not in node_events._forgotten


def test_the_table_has_no_redundant_node_index():
    table = node_events.NodeEventRow.__table__
    assert not table.c.node_id.index
    assert any([c.name for c in ix.columns][:1] == ["node_id"] for ix in table.indexes)


def test_an_attribution_that_blows_up_never_fails_the_read(monkeypatch):
    _oom_row()

    def boom(*_a, **_k):
        raise RuntimeError("anything")

    monkeypatch.setattr(node_events, "_attribute", boom)
    assert node_events.history("n1")["events"][0]["kind"] == "mem.oom_kill"


# ── OOM kills from the helper's eBPF probe (#255) ────────────────────────────


def test_a_spark_with_the_helper_shows_a_canned_oom_kill_on_its_timeline():
    profiles.use("10.9.9.8", profiles.SPARK_WITH_HELPER)
    try:
        answer = _service("10.9.9.8").get_host_events()
    finally:
        profiles.reset()
    kills = [e.event for e in answer.events if e.event.kind == "mem.oom_kill"]
    assert len(kills) == 1
    kill = kills[0]
    assert kill.container_id and kill.pid and kill.comm
    # The victim's container, with the allocator named apart from it.
    assert kill.detail["trigger_pid"] != str(kill.pid)
    assert kill.detail["oom_score_adj"] == "-998"


def test_the_simulated_serve_unit_answers_poll_events_with_the_same_kill():
    from spark_pulse.mock import helper_sim

    request = helper_pb2.HelperRequest(
        id=3, poll_events=helper_pb2.PollEvents(after_cursor=0, max=10)
    )
    reply = helper_pb2.HelperReply.FromString(
        helper_sim.dispatch(
            helper_pb2.SERVE,
            request.SerializeToString(),
            profiles.SPARK_WITH_HELPER,
            None,
        )
    )
    kinds = [e.kind for e in reply.events.events]
    assert kinds == ["mem.oom_kill", "mem.reclaim_stall", "net.rdma_reg_mr_failed"]
    assert reply.events.next_cursor == 3 and reply.events.events[0].seq == 1
    # Read from the cursor: nothing new.
    again = helper_pb2.HelperReply.FromString(
        helper_sim.dispatch(
            helper_pb2.SERVE,
            helper_pb2.HelperRequest(
                id=4, poll_events=helper_pb2.PollEvents(after_cursor=3)
            ).SerializeToString(),
            profiles.SPARK_WITH_HELPER,
            None,
        )
    )
    assert not again.events.events and again.events.next_cursor == 3


def test_the_ebpf_probe_is_a_capability_or_says_why_not():
    from spark_pulse.mock import helper_sim

    with_helper = profiles.SPARK_WITH_HELPER
    assert "ebpf.oom" in helper_sim.capabilities_for(helper_pb2.SERVE, with_helper)
    assert "ebpf.oom" not in helper_sim.capabilities_for(
        helper_pb2.ACTIONS, with_helper
    )
    refused = profiles.replace(
        with_helper,
        helper_ebpf=(),
        helper_unavailable=(("ebpf.oom", "this kernel has no BTF"),),
    )
    assert "ebpf.oom" not in helper_sim.capabilities_for(helper_pb2.SERVE, refused)
    (missing,) = helper_sim.unavailable_for(refused)
    assert (missing.capability, missing.reason) == (
        "ebpf.oom",
        "this kernel has no BTF",
    )


# ── Host events on the run's timeline (#258) ─────────────────────────────────


def _published(monkeypatch):
    seen = []
    monkeypatch.setattr(
        tools.native_runtime,
        "publish_event",
        lambda event_type, run, message="", metadata=None: seen.append(
            (event_type, run, message, metadata)
        ),
    )
    return seen


def _attributed(kinds):
    answer = _answer([(i + 1, kind) for i, kind in enumerate(kinds)], len(kinds))
    for stamped in answer.events:
        stamped.event.container_id = "abcdef123456789"
        stamped.event.detail["duration_ms"] = "1840"
        # A second ago: at or before a failure that happens now, inside its window.
        stamped.event.time_unix_ms = int(time.time() * 1000) - 1000 + stamped.seq
    return answer


def test_kills_and_registration_failures_are_per_event_on_the_runs_timeline_once(
    monkeypatch,
):
    seen = _published(monkeypatch)
    owners = {"abcdef123456": "run-9"}
    answer = _attributed(["mem.oom_kill", "net.rdma_reg_mr_failed"])
    node_events.record("n1", answer, owners)
    # One type per kind, so the stored timeline still says which it was.
    assert [(e[0].value, e[1]) for e in seen] == [
        ("host_oom_kill", "run-9"),
        ("host_rdma_failure", "run-9"),
    ]
    assert "OOM killer" in seen[0][2]
    assert seen[1][3]["kind"] == "net.rdma_reg_mr_failed" and seen[1][3]["node"] == "n1"
    # Read again from the same source: stored once, published once.
    node_events.record("n1", answer, owners)
    assert len(seen) == 2


def test_stalls_collapse_to_one_entry_per_container_per_minute(monkeypatch):
    seen = _published(monkeypatch)
    owners = {"abcdef123456": "run-9"}
    node_events._stall_buckets.clear()
    answer = _attributed(["mem.reclaim_stall"] * 5)
    for i, stamped in enumerate(answer.events):
        stamped.event.time_unix_ms = 1_800_000_000_000 + i * 1000  # one minute
        stamped.event.detail["duration_ms"] = str(100 * (i + 1))
    node_events.record("n1", answer, owners)
    # Nothing yet: the minute is still open.
    stalls = [e for e in seen if e[3]["kind"] == "mem.reclaim_stall"]
    assert stalls == []
    assert node_events.flush_stalls(now=1_800_000_000 + 30) == 0
    assert node_events.flush_stalls(now=1_800_000_000 + 120) == 1
    stalls = [e for e in seen if e[3]["kind"] == "mem.reclaim_stall"]
    assert len(stalls) == 1 and stalls[0][0].value == "host_stall"
    meta = stalls[0][3]
    assert meta["count"] == 5 and meta["max_duration_ms"] == 500
    assert "5 times" in stalls[0][2] and "500 ms" in stalls[0][2]
    # A kill in the same minute is not folded into it.
    node_events.record("n2", _attributed(["mem.oom_kill"]), owners)
    assert any(e[3]["kind"] == "mem.oom_kill" for e in seen)


def test_a_new_minute_flushes_the_one_before_it(monkeypatch):
    seen = _published(monkeypatch)
    node_events._stall_buckets.clear()
    answer = _attributed(["mem.reclaim_stall", "mem.reclaim_stall"])
    answer.events[0].event.time_unix_ms = 1_800_000_000_000
    answer.events[1].event.time_unix_ms = 1_800_000_000_000 + 61_000
    node_events.record("n1", answer, {"abcdef123456": "run-9"})
    counts = [e[3]["count"] for e in seen if e[3]["kind"] == "mem.reclaim_stall"]
    assert counts == [1]


def test_an_event_with_no_run_or_of_another_kind_is_not_published(monkeypatch):
    seen = _published(monkeypatch)
    node_events.record("n1", _attributed(["mem.oom_kill"]), {})
    node_events.record(
        "n2", _attributed(["ebpf.something_else"]), {"abcdef123456": "run-9"}
    )
    assert seen == []


def test_a_publish_that_fails_does_not_lose_the_stored_event(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no broadcaster")

    monkeypatch.setattr(tools.native_runtime, "publish_event", boom)
    written = node_events.record(
        "n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"}
    )
    assert written == 1
    assert _kinds("n1") == ["mem.oom_kill"]


def test_the_run_event_messages_read_as_sentences():
    msg = node_events.run_event_message
    assert msg("mem.oom_kill", "", 0, {}) == "The kernel's OOM killer killed a process"
    assert "compaction for 12 ms" in msg(
        "mem.reclaim_stall", "x", 3, {"kind": "compaction", "duration_ms": "12"}
    )
    assert "ENOMEM" in msg("net.rdma_reg_mr_failed", "x", 3, {"errno_name": "ENOMEM"})
    assert msg("other", "x", 0, {}) == "other: x"


def test_a_failed_run_names_the_host_event_that_killed_it(monkeypatch):
    _published(monkeypatch)
    node_events.record("n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    cause = node_events.failure_cause("run-9")
    assert "OOM killer" in cause and cause.endswith("on n1")
    # A stall does not explain a failure, another run's event is not this one's,
    # and an event outside the window is old news.
    assert node_events.failure_cause("run-other") == ""
    assert node_events.failure_cause("") == ""
    assert node_events.failure_cause("run-9", now=time.time() + 3600) == ""
    # Nor is one that came after the failure.
    assert node_events.failure_cause("run-9", now=time.time() - 3600) == ""
    node_events.record(
        "n2", _attributed(["mem.reclaim_stall"]), {"abcdef123456": "run-8"}
    )
    assert node_events.failure_cause("run-8") == ""


def test_a_host_event_is_labelled_as_one_above_the_engine_exit_message(monkeypatch):
    from spark_pulse.tools.backends.docker import state

    _published(monkeypatch)
    node_events.record(
        "n1", _attributed(["net.rdma_reg_mr_failed"]), {"abcdef123456": "run-9"}
    )
    text = state._with_host_cause("run-9", "engine exited\nTraceback")
    assert text.startswith("Host event: RDMA memory registration failed")
    assert "Root cause:" not in text
    assert text.endswith("engine exited\nTraceback")
    # Nothing attributed: the text is untouched, and said once only.
    assert state._with_host_cause("run-none", "plain") == "plain"
    assert state._with_host_cause("run-9", text) == text


def test_a_plan_or_pull_error_does_not_name_a_kill(monkeypatch):
    """Only the engine-exit and readiness messages ask for the host cause."""
    from spark_pulse.tools.backends.docker import state

    _published(monkeypatch)
    node_events.record("n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    written = {}
    monkeypatch.setattr(
        state, "_update_record", lambda *_a, **kw: written.update(kw) or {}
    )
    state._record_error("run-9", "pull failed: no matching manifest")
    assert written["error_message"] == "pull failed: no matching manifest"


def test_an_oom_kill_reads_as_an_error_and_a_stall_as_a_warning():
    from spark_pulse.tools.events import DeploymentEvent, EventType

    def of(level):
        return DeploymentEvent(
            event_type=EventType.HOST_EVENT, metadata={"severity": level}
        ).severity

    assert (of(3), of(2), of(1)) == ("error", "warning", "info")
    assert DeploymentEvent(event_type=EventType.HOST_EVENT).severity == "warning"


def _failed_record(monkeypatch, status="error", stopped=None, message="engine exited"):
    from datetime import datetime, timezone

    from spark_pulse.tools.backends.docker import state

    record = {
        "id": "run-9",
        "status": status,
        "error_message": message,
        "stopped_at": (stopped or datetime.now(timezone.utc)).isoformat(),
    }
    store = {"run-9": record}
    monkeypatch.setattr(state, "get_deployment", lambda rid: store.get(rid))

    def update(rid, only_if=None, **fields):
        rec = store.get(rid)
        if rec is None or (only_if and not only_if(rec)):
            return None
        rec.update(fields)
        return rec

    monkeypatch.setattr(state, "_update_record", update)
    return record


def test_a_kill_read_after_the_run_failed_is_added_to_its_error(monkeypatch):
    _published(monkeypatch)
    record = _failed_record(monkeypatch)
    node_events.record("n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    assert record["error_message"].startswith("Host event: The kernel's OOM killer")
    assert record["error_message"].endswith("engine exited")
    assert record["status"] == "error"
    # Once: a second kill does not stack a second line.
    node_events.record("n2", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    assert record["error_message"].count("Host event:") == 1


def test_a_running_or_long_failed_run_is_left_alone(monkeypatch):
    from datetime import datetime, timedelta, timezone

    _published(monkeypatch)
    running = _failed_record(monkeypatch, status="running")
    node_events.record("n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    assert running["error_message"] == "engine exited"
    old = _failed_record(
        monkeypatch, stopped=datetime.now(timezone.utc) - timedelta(hours=2)
    )
    node_events.record("n2", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    assert old["error_message"] == "engine exited"


def test_a_cause_must_be_at_or_before_the_failure_and_within_a_minute():
    ok = node_events.cause_applies
    assert ok(1000.0, 1000.0) and ok(940.0, 1000.0)
    assert not ok(1000.1, 1000.0)  # after
    assert not ok(939.9, 1000.0)  # more than a minute before


def _record_with_engine(patterns):
    return {
        "id": "run-9",
        "ranks": [{"rank": 0, "node": "n1", "serve_patterns": patterns}],
    }


def test_only_the_engine_or_the_containers_pid_one_counts_as_the_victim():
    rec = _record_with_engine(["/workspace/launch.sh", "vllm"])
    victim = node_events.victim_is_engine
    assert victim("run-9", "VLLM::EngineCore", {}, rec)
    assert victim("run-9", "sleep", {"ns_pid": "1"}, rec)  # the keepalive
    assert not victim("run-9", "pgrep", {"ns_pid": "412"}, rec)
    assert not victim("run-9", "", {}, rec)
    # A record that names no engine to compare is allowed rather than dropped.
    assert victim("run-9", "anything", {}, _record_with_engine([]))


def test_a_kill_of_something_else_in_the_container_is_not_the_runs_cause(monkeypatch):
    from spark_pulse.tools.backends.docker import state

    _published(monkeypatch)
    record = _failed_record(monkeypatch)
    record["ranks"] = [{"rank": 0, "node": "n1", "serve_patterns": ["vllm"]}]
    answer = _attributed(["mem.oom_kill"])
    answer.events[0].event.comm = "pgrep"
    node_events.record("n1", answer, {"abcdef123456": "run-9"})
    assert record["error_message"] == "engine exited"
    assert state.get_deployment("run-9") is record


def test_the_annotation_is_followed_by_an_event_with_the_same_text(monkeypatch):
    seen = _published(monkeypatch)
    record = _failed_record(monkeypatch)
    node_events.record("n1", _attributed(["mem.oom_kill"]), {"abcdef123456": "run-9"})
    follow = [e for e in seen if e[0].value == "deployment_error"]
    assert len(follow) == 1 and follow[0][2] == record["error_message"]


def test_an_event_after_the_failure_does_not_annotate_it(monkeypatch):
    _published(monkeypatch)
    record = _failed_record(monkeypatch)
    answer = _attributed(["mem.oom_kill"])
    answer.events[0].event.time_unix_ms = int(time.time() * 1000) + 120_000
    node_events.record("n1", answer, {"abcdef123456": "run-9"})
    assert record["error_message"] == "engine exited"


# ── The GPU sensor's Xid events (#317) ───────────────────────────────────────


def test_a_simulated_xid_appears_once_with_its_code():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_xid(79)
    assert _poll(sampler, service) == 1
    assert _poll(sampler, service) == 0, "polling again does not duplicate it"
    shown = node_events.history("n1")["events"]
    assert len(shown) == 1
    event = shown[0]
    assert (event["kind"], event["source"], event["detail"]["xid"]) == (
        "gpu.xid",
        "sensor",
        "79",
    )
    assert sampler.source("n1", "sensor") == {"available": True, "reason": None}


def test_a_sensor_xid_read_again_after_an_agent_restart_is_stored_once():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_xid(48)
    _poll(sampler, service)
    service.restart_host_ring()
    _poll(sampler, service)
    assert _kinds("n1").count("gpu.xid") == 1


def test_a_sensor_that_is_down_reports_no_events_and_says_why():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_xid(79)
    service.set_sensor_down("NVML did not start: no driver")
    assert _poll(sampler, service) == 0
    assert node_events.history("n1")["events"] == []
    assert sampler.source("n1", "sensor") == {
        "available": False,
        "reason": "NVML did not start: no driver",
    }
    status = sampler.status("n1")
    assert status["reachable"] is True
    assert [x for x in status["sources"] if x["source"] == "sensor"] == [
        {
            "source": "sensor",
            "available": False,
            "reason": "NVML did not start: no driver",
        }
    ]
    # Back up: the Xid it kept is delivered then, once.
    service.set_sensor_down(None)
    assert _poll(sampler, service) == 1
    assert sampler.source("n1", "sensor")["available"] is True


def test_a_refused_xid_registration_from_the_profile_is_unavailable():
    why = "GPU 0 refused the Xid registration (not supported)"
    profiles.use(
        "10.9.9.8", profiles.replace(profiles.SPARK, gpu_events_unavailable=why)
    )
    try:
        sampler = node_events.EventSampler()
        _poll(sampler, _service("10.9.9.8"))
    finally:
        profiles.reset()
    assert sampler.source("n1", "sensor") == {"available": False, "reason": why}


def test_an_agent_that_does_not_say_is_unknown_not_watching():
    class Old:
        def get_host_events(self, *_a):
            return pb.HostEvents(next_seq=0, boot_epoch=7)

        def list_managed_containers(self, labels=None):
            return []

    sampler = node_events.EventSampler()
    _poll(sampler, Old())
    assert sampler.source("n1", "sensor") == {"available": None, "reason": None}


def test_an_empty_sources_list_after_a_real_one_keeps_the_last_verdict():
    """A concurrent poll on the agent's side once answered with no sources:
    a real "not watching" must not vanish with it."""
    service, sampler = _service(), node_events.EventSampler()
    service.set_sensor_down("NVML did not start")
    _poll(sampler, service)

    class Busy:
        def get_host_events(self, *_a):
            return pb.HostEvents(next_seq=0, boot_epoch=service.host_ring_epoch)

        def list_managed_containers(self, labels=None):
            return []

    _poll(sampler, Busy())
    assert sampler.source("n1", "sensor") == {
        "available": False,
        "reason": "NVML did not start",
    }


def test_an_empty_sources_list_from_a_restarted_agent_is_believed():
    """An agent replaced by one older than the field (a new ``boot_epoch``)
    says nothing about its sources: unknown, not the last agent's verdict."""
    service, sampler = _service(), node_events.EventSampler()
    service.set_sensor_down("NVML did not start")
    _poll(sampler, service)

    class Older:
        def get_host_events(self, *_a):
            return pb.HostEvents(next_seq=0, boot_epoch=service.host_ring_epoch + 1)

        def list_managed_containers(self, labels=None):
            return []

    _poll(sampler, Older())
    assert sampler.source("n1", "sensor") == {"available": None, "reason": None}


def test_a_sensor_still_starting_is_unknown_with_its_reason():
    answer = pb.HostEvents(next_seq=0, boot_epoch=7)
    answer.sources.add(
        source="sensor",
        state=pb.HostEventSource.STATE_UNKNOWN,
        reason="the GPU event watcher is starting",
    )

    class Starting:
        def get_host_events(self, *_a):
            return answer

        def list_managed_containers(self, labels=None):
            return []

    sampler = node_events.EventSampler()
    _poll(sampler, Starting())
    assert sampler.source("n1", "sensor") == {
        "available": None,
        "reason": "the GPU event watcher is starting",
    }


def test_an_unreachable_node_forgets_what_its_sensor_said():
    service, sampler = _service(), node_events.EventSampler()
    _poll(sampler, service)
    assert sampler.source("n1", "sensor")["available"] is True

    class Gone:
        def get_host_events(self, *_a):
            raise ConnectionError("no agent")

    _poll(sampler, Gone())
    assert sampler.source("n1", "sensor") == {"available": None, "reason": None}


def test_a_sensor_restart_is_a_gap_row_and_the_new_xid_is_kept():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_xid(79)
    _poll(sampler, service)
    service.restart_sensor()
    service.emit_xid(48)
    _poll(sampler, service)
    shown = node_events.history("n1")["events"]
    # Newest first.
    assert [e["kind"] for e in shown] == ["gpu.xid", "gap", "gpu.xid"]
    assert shown[1]["detail"]["reason"] == "source_restart"
    assert shown[0]["detail"]["xid"] == "48"


def test_a_profile_sensor_event_goes_to_the_sensor_not_the_helper():
    from spark_pulse.mock import helper_sim

    profile = profiles.replace(
        profiles.SPARK_WITH_HELPER,
        host_events=(
            {"kind": "gpu.xid", "source": "sensor", "detail": {"xid": "79"}},
            {"kind": "mem.oom_kill", "pid": 3},
        ),
    )
    profiles.use("10.9.9.7", profile)
    try:
        answer = _service("10.9.9.7").get_host_events()
        reply = helper_pb2.HelperReply.FromString(
            helper_sim.dispatch(
                helper_pb2.SERVE,
                helper_pb2.HelperRequest(
                    id=1, poll_events=helper_pb2.PollEvents()
                ).SerializeToString(),
                profile,
                None,
            )
        )
    finally:
        profiles.reset()
    by_source = {e.source: e.event.kind for e in answer.events}
    assert by_source == {"helper": "mem.oom_kill", "sensor": "gpu.xid"}
    assert [e.kind for e in reply.events.events] == ["mem.oom_kill"]


def test_the_route_says_whether_the_sensor_is_watching(client):
    node = client.get("/api/nodes").json()[0]
    service = tools.node_service.NodeServices()(
        tools.node_stats._node_for(tools.node_registry.get_node(node["id"]))
    )
    service.emit_xid(31)
    node_events.get_sampler().poll_once()
    shown = client.get(f"/api/nodes/{node['id']}/events?kind=gpu.xid").json()
    assert shown["events"][0]["detail"]["xid"] == "31"
    assert {"source": "sensor", "available": True, "reason": None} in shown["sources"]
    service.set_sensor_down("the GPU sensor hung (no answer in 8s); it was killed")
    try:
        node_events.get_sampler().poll_once()
        down = client.get(f"/api/nodes/{node['id']}/events").json()
    finally:
        service.set_sensor_down(None)
    assert down["sources"][0]["available"] is False
    assert "hung" in down["sources"][0]["reason"]


def test_the_memory_guards_warning_is_a_node_event_with_its_numbers():
    service, sampler = _service(), node_events.EventSampler()
    service.emit_guard_event(
        "mem.guard_warn",
        avail_bytes=2_147_483_648,
        psi_full_avg10="31.20",
        swapin_per_s=4200,
    )
    assert _poll(sampler, service) == 1
    event = node_events.history("n1")["events"][0]
    assert event["kind"] == "mem.guard_warn"
    assert event["detail"]["psi_full_avg10"] == "31.20"
    # It belongs to no run: the node was short, whoever was on it.
    assert not event["run_id"]
    # And it is a source that can say it is watching.
    sources = {x["source"]: x for x in sampler.status("n1")["sources"]}
    assert sources["guard"]["available"] is True


def test_a_guard_that_is_off_is_not_watching_and_says_so():
    from spark_pulse.mock import docker as mock_docker

    service, sampler = _service(), node_events.EventSampler()
    mock_docker._GUARD_MODES[service.address] = "off"
    try:
        _poll(sampler, service)
        shown = sampler.source("n1", "guard")
    finally:
        mock_docker._GUARD_MODES.pop(service.address, None)
    assert shown["available"] is False
    assert "off" in shown["reason"]
