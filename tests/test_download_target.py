"""Where a model download runs (#287): the decision."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse.tools import download_target as dt


def _node(id_, *, control=False):
    return SimpleNamespace(
        id=id_, name=id_, address=id_, is_control_plane=control, state="alive"
    )


class Probes:
    def __init__(self, *, agent=True, room=True, free=None, reach=None):
        self.agent, self.room = agent, room
        self.free, self.reach = free or {}, reach or {}

    def control_has_agent(self):
        return self.agent

    def control_has_room(self, needed):
        return self.room

    def node_free_bytes(self, record):
        return self.free.get(record.id)

    def node_reach(self, record):
        return self.reach.get(record.id, "unknown")


@pytest.fixture
def fleet(monkeypatch):
    nodes = [_node("a"), _node("b")]
    monkeypatch.setattr(dt, "_candidates", lambda: nodes)
    monkeypatch.setattr(dt, "_all_known", lambda: nodes + [_node("ctl", control=True)])
    return nodes


def test_modes_parse_and_refuse_the_rest():
    assert dt.parse_mode("auto") == ("auto", "")
    assert dt.parse_mode("control") == ("control", "")
    assert dt.parse_mode("node:abc") == ("node", "abc")
    with pytest.raises(ValueError, match="control, auto or node"):
        dt.parse_mode("elsewhere")
    with pytest.raises(ValueError):
        dt.parse_mode("node:")


def test_auto_keeps_the_control_node_when_it_has_an_agent_and_room(fleet):
    t = dt.resolve(mode="auto", needed_bytes=10, probes=Probes())
    assert t.kind == dt.KIND_CONTROL


def test_auto_prefers_the_rank_zero_node_without_room_here(fleet):
    p = Probes(
        room=False,
        free={"a": 100, "b": 900},
        reach={"a": "reachable", "b": "reachable"},
    )
    t = dt.resolve(mode="auto", needed_bytes=10, deploy_node="a", probes=p)
    assert (t.kind, t.node_id) == (dt.KIND_NODE, "a")


def test_auto_skips_rank_zero_that_cannot_reach_the_hub(fleet):
    p = Probes(
        agent=False,
        free={"a": 100, "b": 900},
        reach={"a": "unreachable", "b": "reachable"},
    )
    t = dt.resolve(mode="auto", needed_bytes=10, deploy_node="a", probes=p)
    assert t.node_id == "b"


def test_auto_takes_the_roomiest_reachable_node_never_an_unknown_one(fleet):
    p = Probes(
        room=False,
        free={"a": 900, "b": 100},
        reach={"a": "unknown", "b": "reachable"},
    )
    assert dt.resolve(mode="auto", needed_bytes=10, probes=p).node_id == "b"


def test_auto_with_nowhere_says_why(fleet):
    p = Probes(
        room=False,
        free={"a": 1, "b": 1},
        reach={"a": "reachable", "b": "reachable"},
    )
    with pytest.raises(ValueError, match="no machine can download"):
        dt.resolve(mode="auto", needed_bytes=10, probes=p)


def test_a_named_node_is_taken_or_refused_never_replaced(fleet):
    p = Probes(free={"a": 5})
    with pytest.raises(ValueError, match="Not enough free disk"):
        dt.resolve(mode="auto", requested_node="a", needed_bytes=10, probes=p)
    with pytest.raises(ValueError, match="no registered node"):
        dt.resolve(mode="control", requested_node="zzz", probes=p)
    named = dt.resolve(
        mode="control", requested_node="b", probes=Probes(free={"b": 50})
    )
    assert named.node_id == "b"


def test_the_setting_can_pin_a_node_and_control_is_literal(fleet):
    assert dt.resolve(mode="node:a", probes=Probes()).node_id == "a"
    assert (
        dt.resolve(mode="control", probes=Probes(agent=False)).kind == dt.KIND_CONTROL
    )


def test_free_bytes_prefers_home_then_root():
    def d(m, f):
        return SimpleNamespace(mount=m, free_bytes=f)

    assert dt.hub_free_bytes([d("/", 1), d("/home", 7)]) == 7
    assert dt.hub_free_bytes([d("/data", 9), d("/", 3)]) == 3
    assert dt.hub_free_bytes([d("/data", 9), d("/x", 3)]) == 9
    assert dt.hub_free_bytes([]) is None
