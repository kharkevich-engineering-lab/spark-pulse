"""``ConfigureFabricPort`` on the simulated helper (#306).

The real validation is Rust (`helper/src/catalogue.rs`, tested there). This holds
the simulation to the same refusals, and the proto to the contract the issue
binds: the action is disruptive, hosted by ``actions``, takes no connection name,
and the helper's own table agrees with the declaration."""

from __future__ import annotations

import pytest

from spark_pulse.agent import helper_pb2, helper_registry
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.bootstrap_node import SimulatedNode
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper

ADDRESS = "10.9.8.8"


@pytest.fixture(autouse=True)
def _clean():
    profiles.reset()
    helper_sim.reset()
    yield
    profiles.reset()
    helper_sim.reset()


def service() -> MockDockerService:
    profiles.use(ADDRESS, profiles.SPARK_WITH_HELPER)
    svc = MockDockerService()
    svc.address = ADDRESS
    return svc


def configure(svc, **fields):
    request = helper_pb2.ConfigureFabricPort(
        **{"netdev": "enp1s0f1np1", "cidr": "192.168.177.11/24", "mtu": 9000, **fields}
    )
    return helper.invoke(object(), request, services=lambda node: svc)


def test_the_action_is_declared_disruptive_on_the_actions_unit():
    declaration = next(
        a for a in helper_registry.actions() if a.name == "ConfigureFabricPort"
    )
    assert declaration.disruptive is True
    assert declaration.unit == "ACTIONS"
    assert not declaration.write_paths
    assert not declaration.capabilities
    assert helper.unit_of(helper_pb2.ConfigureFabricPort()) == "ACTIONS"


def test_the_request_carries_no_connection_name_or_argv():
    fields = {f.name for f in helper_pb2.ConfigureFabricPort.DESCRIPTOR.fields}
    assert fields == {"netdev", "cidr", "mtu", "validate_only"}
    with pytest.raises(ValueError):
        helper_pb2.ConfigureFabricPort(connection_name="x")


def test_the_simulated_helper_advertises_the_capability_on_actions_only():
    running = profiles.SPARK_WITH_HELPER
    actions = helper_sim.capabilities_for(helper_pb2.ACTIONS, running)
    serve = helper_sim.capabilities_for(helper_pb2.SERVE, running)
    assert "action.configure_fabric_port" in actions
    assert "action.configure_fabric_port" not in serve


def test_it_configures_the_named_port_and_names_the_connection_itself(tmp_path):
    node = SimulatedNode(ADDRESS, tmp_path)
    node.nm_profiles = {
        "Wired connection 1": {
            "device": "enp1s0f1np1",
            "autoconnect": True,
            "active": True,
        }
    }
    helper_sim.bind_node(ADDRESS, node)
    reply = configure(service())
    assert reply.connection_name == "spark-pulse-enp1s0f1np1"
    assert node.addresses["enp1s0f1np1"] == "192.168.177.11/24"
    assert node.mtus["enp1s0f1np1"] == 9000
    # The competing profile is quieted, ours is up and autoconnects.
    assert node.nm_profiles["Wired connection 1"]["autoconnect"] is False
    assert node.nm_profiles["Wired connection 1"]["active"] is False
    assert node.nm_profiles["spark-pulse-enp1s0f1np1"]["active"] is True
    assert any("quieted" in step for step in reply.steps)
    # A second apply modifies rather than adds.
    again = configure(service(), cidr="192.168.177.12/24")
    assert any("modified connection" in step for step in again.steps)


@pytest.mark.parametrize("validate_only", [True, False])
def test_our_own_profile_bound_to_another_port_is_refused_before_a_change(
    tmp_path, validate_only
):
    node = SimulatedNode(ADDRESS, tmp_path)
    node.nm_profiles = {
        "Wired connection 1": {
            "device": "enp1s0f1np1",
            "autoconnect": True,
            "active": True,
        },
        "spark-pulse-enp1s0f1np1": {
            "device": "enp1s0f0np0",
            "autoconnect": True,
            "active": False,
        },
    }
    helper_sim.bind_node(ADDRESS, node)
    with pytest.raises(helper.HelperRefused, match="not ours to change"):
        configure(service(), validate_only=validate_only)
    # Nothing was quieted.
    assert node.nm_profiles["Wired connection 1"]["autoconnect"] is True
    assert "enp1s0f1np1" not in node.addresses


@pytest.mark.parametrize(
    "fields",
    [
        {"netdev": "eth0"},  # not behind an RDMA device
        {"netdev": ""},
        {"netdev": "-h"},
        {"netdev": "enp1s0f1np1 extra"},
        {"cidr": "192.168.177.11"},
        {"cidr": "192.168.177.11/7"},
        {"cidr": "192.168.177.11/31"},
        {"cidr": "192.168.177.300/24"},
        {"cidr": "fe80::1/64"},
        {"cidr": "192.168.177.011/24"},
        {"cidr": "192.168.177.11/+24"},
        {"cidr": "192.168.177.11/024"},
        {"cidr": "192.168.177.11/24 "},
        {"cidr": "192.168.177.11/\uff12\uff14"},
        {"cidr": "192.168.177.11/-24"},
        # Not an address a port can be given.
        {"cidr": "0.0.0.0/24"},
        {"cidr": "127.0.0.1/8"},
        {"cidr": "224.0.0.1/8"},
        {"cidr": "169.254.1.1/16"},
        {"cidr": "255.255.255.255/8"},
        # The network or broadcast address of its own subnet.
        {"cidr": "192.168.177.0/24"},
        {"cidr": "192.168.177.255/24"},
        {"cidr": "10.0.0.0/8"},
        {"cidr": "10.255.255.255/8"},
        {"cidr": "192.168.1.0/30"},
        {"cidr": "192.168.1.3/30"},
        {"mtu": 1499},
        {"mtu": 9217},
        {"mtu": 0},
    ],
)
def test_every_field_is_checked_and_a_bad_one_changes_nothing(tmp_path, fields):
    node = SimulatedNode(ADDRESS, tmp_path)
    helper_sim.bind_node(ADDRESS, node)
    with pytest.raises(helper.HelperRefused) as refused:
        configure(service(), **fields)
    assert refused.value.kind == "INVALID_ARGUMENT"
    assert node.addresses == {}
    assert not node.nm_profiles


def test_the_edges_of_the_bounds_are_accepted():
    for fields in (
        {"cidr": "10.0.0.1/8", "mtu": 1500},
        {"cidr": "10.0.0.1/30", "mtu": 9216},
    ):
        assert configure(service(), **fields).connection_name


def test_validate_only_checks_and_changes_nothing(tmp_path):
    node = SimulatedNode(ADDRESS, tmp_path)
    helper_sim.bind_node(ADDRESS, node)
    reply = configure(service(), validate_only=True)
    assert reply.connection_name == "spark-pulse-enp1s0f1np1"
    assert not reply.steps and node.addresses == {} and not node.nm_profiles
    with pytest.raises(helper.HelperRefused):
        configure(service(), validate_only=True, mtu=100)


def test_the_ports_it_finds_are_the_bound_nodes_not_the_requests_profile(tmp_path):
    from dataclasses import replace

    # The unit is addressed through a machine with the ports; the node the
    # request acts on has none, and the helper goes by the node.
    bare = replace(profiles.SPARK_WITH_HELPER, rdma_ports=())
    node = SimulatedNode(ADDRESS, tmp_path, profile=bare)
    helper_sim.bind_node(ADDRESS, node)
    with pytest.raises(helper.HelperRefused) as refused:
        configure(service())
    assert "not behind an RDMA device" in refused.value.detail


# ── The wait is derived from the Rust side's numbers ──────────────────────────


def _rust_number(path: str, pattern: str) -> float:
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parent.parent / path).read_text()
    match = re.search(pattern, text, re.S)
    assert match, f"{pattern!r} not found in {path}"
    return float(match.group(1))


def test_the_fabric_wait_is_held_in_step_with_the_rust_timeouts():
    from spark_pulse.agent import sync_service

    assert sync_service.FABRIC_ACTION_SECONDS == _rust_number(
        "helper/src/catalogue.rs",
        r"impl Action for ConfigureFabricPort \{.*?const TIMEOUT: Duration = "
        r"Duration::from_secs\((\d+)\)",
    )
    assert sync_service.FABRIC_CLIENT_MARGIN_SECONDS == _rust_number(
        "helper/src/client.rs", r"const MARGIN: Duration = Duration::from_secs\((\d+)\)"
    )
    assert sync_service.FABRIC_READBACK_SECONDS == _rust_number(
        "agent/src/executor/fabric.rs",
        r"const READBACK_TIMEOUT: Duration = Duration::from_secs\((\d+)\)",
    )
    assert sync_service.FABRIC_NMCLI_SECONDS == _rust_number(
        "agent/src/executor/fabric.rs",
        r"const NMCLI_TIMEOUT: Duration = Duration::from_secs\((\d+)\)",
    )


def test_the_fabric_wait_covers_every_port_validated_changed_and_read_back():
    from spark_pulse.agent import sync_service
    from spark_pulse.agent.sync_service import (
        FABRIC_ACTION_SECONDS,
        FABRIC_CLIENT_MARGIN_SECONDS,
        FABRIC_READBACK_SECONDS,
        fabric_timeout,
    )

    per_call = FABRIC_ACTION_SECONDS + FABRIC_CLIENT_MARGIN_SECONDS
    four = fabric_timeout(4, 4)
    assert four >= 4 * 2 * per_call + 8 * FABRIC_READBACK_SECONDS
    # A validation that times out falls back to sudo: one wait, then its calls.
    sudo = (
        per_call
        + sync_service.FABRIC_NMCLI_SECONDS
        + sync_service.FABRIC_ASSUMED_PROFILES
        * sync_service.FABRIC_SUDO_CALLS_PER_PROFILE
        * sync_service.FABRIC_NMCLI_SECONDS
        + 4
        * sync_service.FABRIC_SUDO_CALLS_PER_PORT
        * sync_service.FABRIC_NMCLI_SECONDS
    )
    assert four >= sudo + 8 * FABRIC_READBACK_SECONDS
    # More ports never shorten it, and it is never below the old flat budget.
    assert fabric_timeout(1, 0) <= fabric_timeout(2, 0) <= four
    assert fabric_timeout(0, 0) >= 120.0


def test_the_wait_the_service_hands_the_hub_is_the_derived_one(monkeypatch):
    import asyncio

    from spark_pulse.agent import sync_service

    seen = {}

    class Ops:
        timeout = None

        async def configure_fabric(self, interfaces, peers, timeout=None):
            seen["hub"] = timeout
            return "result"

    service = sync_service.AgentNodeService.__new__(sync_service.AgentNodeService)
    service.ops = Ops()
    service.label = "x"

    def run(coro, *, timeout=None):
        seen["future"] = timeout
        return asyncio.run(coro)

    monkeypatch.setattr(service, "_run", run)
    ports = [("a", "n", "10.0.0.1/24", 9000)] * 4
    peers = [("a", "10.0.0.2")] * 4
    assert service.configure_fabric(ports, peers) == "result"
    expected = sync_service.fabric_timeout(4, 4)
    assert seen == {"hub": expected, "future": expected}


def test_a_node_whose_unit_is_stopped_is_not_delivered_to_not_refused():
    from spark_pulse.agent.errors import NodeOperationError

    svc = service()
    svc.set_helper_unit("ACTIONS", "STOPPED")
    with pytest.raises(helper.HelperUnavailable):
        configure(svc)
    svc.set_helper_unit("ACTIONS", "REFUSED")
    with pytest.raises(helper.HelperUnavailable):
        configure(svc)
    # The agent's own kinds: a connect that failed versus a hang-up.
    stopped = service()
    stopped.set_helper_unit("ACTIONS", "STOPPED")
    with pytest.raises(NodeOperationError) as raised:
        stopped.invoke_helper(helper_pb2.ACTIONS, b"")
    assert raised.value.error_type == "HelperNotDelivered"
