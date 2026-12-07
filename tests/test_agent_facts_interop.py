"""Interface classification, pinned from the control plane's side.

The agent classifies interfaces to build a node's hardware fingerprint, and
the control plane classifies them to fill that node's record. Two
implementations of one naming rule, in two languages, and the fingerprint
*excludes* docker interfaces — so a disagreement about which names are docker
changes the fingerprint, and a node whose fingerprint moves reports a reimage
on every heartbeat.

`agent/tests/fixtures/interface-classes.json` was generated from
``spark_pulse.tools.discovery._classify_interface``. This asserts the fixture
still matches that function, and `agent/tests/facts_interop.rs` asserts the
agent matches the same fixture. Neither side can change alone without one of
them going red.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spark_pulse.tools.discovery import _classify_interface

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "agent"
    / "tests"
    / "fixtures"
    / "interface-classes.json"
)


def cases() -> dict[str, str]:
    return json.loads(FIXTURE.read_text())["classes"]


def test_the_fixture_still_matches_what_the_control_plane_computes():
    """The fixture is generated, not hand-written; this is the ratchet.

    If someone changes ``_classify_interface`` — adds a prefix, reorders the
    branches — this fails here, and they are told to regenerate the fixture,
    which then fails the agent's side until it is changed too. That is the
    whole mechanism: one fixture, two implementations, no way to move one.
    """
    for name, expected in cases().items():
        assert _classify_interface(name) == expected, (
            f"{name!r} is now {_classify_interface(name)!r} here but {expected!r} "
            "in the fixture the agent is tested against. Regenerate the fixture "
            "and check the agent still agrees."
        )


def test_the_fixture_exercises_every_branch():
    """A shrunken fixture would make the agreement above vacuous."""
    found = set(cases().values())
    assert found == {"loopback", "docker", "infiniband", "ethernet", "other"}


@pytest.mark.parametrize(
    "name,expected",
    [
        ("lo", "loopback"),
        ("docker0", "docker"),
        ("br-1a2b3c", "docker"),
        ("ib0", "infiniband"),
        ("mlx5_0", "infiniband"),
        ("enp1s0", "ethernet"),
        ("eth0", "ethernet"),
        # A RoCE *device* is not a netdev and is not classified as one. The
        # two are routinely confused — `rocep1s0f1` is what NCCL_IB_HCA
        # selects, `enp1s0np1` is the interface it drives — and calling the
        # device "infiniband" here would put it in the fingerprint twice.
        ("rocep1s0f1", "other"),
        # The host end of a container's cable. It comes and goes with the
        # container, so it is docker — counted as hardware, stopping a
        # container changed the node's fingerprint and the ledger denied the
        # node as reimaged. That happened on a control node.
        ("veth1a2b3c", "docker"),
        ("veth8bf252c", "docker"),
    ],
)
def test_the_rules_themselves(name: str, expected: str):
    """Stated directly, so the intent survives a regenerated fixture."""
    assert _classify_interface(name) == expected


def test_node_facts_carry_the_staged_helper_and_default_to_absent():
    """The two facts #247 adds: empty/false from an agent that predates them
    or a node whose bundle carried no helper, and they survive the wire."""
    from spark_pulse.agent import agent_pb2 as pb

    assert pb.NodeFacts().helper_staged_sha256 == ""
    assert pb.NodeFacts().helper_staged_runs is False
    facts = pb.NodeFacts(helper_staged_sha256="ab" * 32, helper_staged_runs=True)
    again = pb.NodeFacts.FromString(facts.SerializeToString())
    assert again.helper_staged_sha256 == "ab" * 32
    assert again.helper_staged_runs is True


def test_node_facts_carry_the_helper_units_on_field_27():
    """`helper_units` (#249): unit, state and version, on the wire number the
    agent's generated code uses. An agent older than the field sends none, which
    reads as unknown, never as absent."""
    from spark_pulse.agent import agent_pb2 as pb
    from spark_pulse.agent import helper_pb2

    assert pb.NodeFacts.DESCRIPTOR.fields_by_name["helper_units"].number == 27
    facts = pb.NodeFacts(
        helper_units=[
            pb.UnitStatus(
                unit=helper_pb2.SERVE, state=pb.UnitStatus.RUNNING, version="1.2.3"
            ),
            pb.UnitStatus(unit=helper_pb2.ACTIONS, state=pb.UnitStatus.STOPPED),
        ]
    )
    again = pb.NodeFacts.FromString(facts.SerializeToString())
    assert [(u.unit, u.state, u.version) for u in again.helper_units] == [
        (helper_pb2.SERVE, pb.UnitStatus.RUNNING, "1.2.3"),
        (helper_pb2.ACTIONS, pb.UnitStatus.STOPPED, ""),
    ]
    assert list(pb.NodeFacts().helper_units) == []
    assert pb.UnitStatus.State.Value("UNKNOWN") == 0, "the zero value is unknown"
