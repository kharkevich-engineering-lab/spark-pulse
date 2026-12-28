"""The one rule for a run that names no node (node_choice.choose)."""

from __future__ import annotations

import pytest

from spark_pulse.tools import node_choice
from spark_pulse.tools.node_choice import CLEAR_ROOM_BYTES, Candidate

GB = 1024**3


def node(id_, left, *, control=False, ready=True, fits=True, readable=True, **kw):
    return Candidate(
        id=id_,
        label=id_,
        address=f"10.0.0.{abs(hash(id_)) % 200}",
        is_control=control,
        readable=readable,
        fits=fits,
        ready=ready,
        left_bytes=None if left is None else left * GB,
        **kw,
    )


@pytest.mark.parametrize(
    "candidates, expected",
    [
        # Room decides between two nodes alike in every other way.
        ([node("a", 20, control=True), node("b", 60)], "b"),
        # The control node breaks a tie.
        ([node("b", 40), node("a", 40, control=True)], "a"),
        ([node("b", 40), node("c", 40)], "b"),
        # A node where it does not fit comes after one where it does.
        ([node("a", 90, control=True, fits=False), node("b", 10)], "b"),
        # Holding the model and image beats a little more room ...
        ([node("a", 50, ready=False), node("b", 45)], "b"),
        # ... but not clearly more room.
        ([node("a", 90, ready=False), node("b", 45)], "a"),
        # Unknown room is not zero: it sorts below any known figure.
        ([node("a", None, control=True), node("b", 5)], "b"),
    ],
)
def test_the_rule_as_a_table(candidates, expected):
    chosen, warnings = node_choice.choose(candidates)
    assert [c.id for c in chosen] == [expected]
    assert warnings == []


def test_a_node_whose_memory_is_in_small_pieces_comes_after_one_with_room():
    broken = node("a", 90, control=True, broken_memory=True)
    chosen, _ = node_choice.choose([broken, node("b", 40)])
    assert chosen[0].id == "b"
    ranked = node_choice.rank([broken, node("b", 40)])
    line = node_choice.reason_for(ranked[0], ranked)
    assert "a skipped" in line and "too small for the GPU driver" in line


def test_a_broken_node_is_still_chosen_when_it_is_the_only_one_with_room():
    broken = node("a", 90, control=True, broken_memory=True)
    chosen, _ = node_choice.choose([broken, node("b", 40, fits=False, memory_ok=False)])
    assert chosen[0].id == "a"
    ranked = node_choice.rank([broken])
    assert "pieces too small" in node_choice.reason_for(ranked[0], ranked)


def test_the_margin_is_16_gib():
    assert CLEAR_ROOM_BYTES == 16 * GB


def test_an_unreadable_node_is_used_only_when_no_readable_one_fits():
    unread = node("a", None, control=True, readable=False, why_not="no answer")
    chosen, warnings = node_choice.choose([unread, node("b", 5)])
    assert chosen[0].id == "b" and warnings == []
    chosen, warnings = node_choice.choose(
        [unread, node("b", 5, fits=False, memory_ok=False)]
    )
    assert chosen[0].id == "a"
    assert "could not be read" in warnings[0]


def test_nothing_fits_says_each_nodes_figure():
    with pytest.raises(ValueError) as caught:
        node_choice.choose(
            [
                node("a", 8, control=True, fits=False, memory_ok=False),
                node("b", 3, fits=False, memory_ok=False),
            ]
        )
    text = str(caught.value)
    assert "a (8 GiB left)" in text and "b (3 GiB left)" in text


def test_a_block_that_is_not_memory_goes_to_the_preflight_not_a_refusal():
    chosen, _ = node_choice.choose(
        [node("a", 50, control=True, fits=False), node("b", 50, fits=False)]
    )
    assert chosen[0].id == "a"


def test_a_cluster_takes_several_with_the_control_node_first():
    chosen, _ = node_choice.choose(
        [node("b", 90), node("a", 60, control=True), node("c", 50)], needed=2
    )
    assert [c.id for c in chosen] == ["a", "b"]


def test_the_reason_says_where_and_why():
    ranked = node_choice.rank([node("b", 61), node("a", 20, control=True)])
    assert node_choice.reason_for(ranked[0], ranked) == (
        "b: 61 GiB left after the run, has the model and the image"
    )
