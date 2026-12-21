"""The fabric checks and fleet-skew (#269): parsers, the MTU expectation, delta
logic, the skew table, the allowlist, and the checks over a simulated node."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse.agent import diagnosis, doctor
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor_checks import fabric as fc
from spark_pulse.agent.doctor_checks import (
    CheckContext,
    FabricRecord,
    Reads,
    evaluate_fleet,
)
from spark_pulse.mock import profiles
from spark_pulse.mock import node_diagnosis
from spark_pulse.mock.bootstrap_node import skewed_pair, spark_like_node
from spark_pulse.tools.fabric_plan import FABRIC_MTU

USER = "alex"
ADDR = {"enp1s0f0np0": "192.168.100.11/24", "enp1s0f1np1": "192.168.101.11/24"}
RECORD = FabricRecord(
    "enp1s0f0np0",
    ("rocep1s0f0", "rocep1s0f1"),
    ("192.168.100.11", "192.168.101.11"),
    ("192.168.100.12",),
)


def node_of(tmp_path, name="n", host="10.1.0.1", **kwargs):
    node = spark_like_node(host, tmp_path / name, password="pw", **kwargs)
    node.addresses.update(ADDR)
    return node


def read(node, spec, ctx: CheckContext | None = None) -> Reads:
    """What the node's agent would answer for ``spec``: typed, never a command."""
    ctx = ctx or CheckContext()
    request = diagnosis.DiagnoseRequest(
        checks=[spec.read],
        peers=list(fc.peers_of(ctx)),
        counters=list(fc.COUNTER_NAMES),
    )
    answer = node_diagnosis.answer(request.to_pb(), node, USER)
    return diagnosis.reads_of(answer, request.checks)[spec.read]


def check(check_id: str, node, ctx: CheckContext):
    spec = dc.check_for(check_id)
    if not spec.applies(ctx):
        return None
    return dc.evaluate_reads(spec, read(node, spec, ctx), ctx, channel="agent")


# -- parsers ---------------------------------------------------------------


def test_the_rate_string_parses_to_gigabits():
    assert fc.parse_rate_gbps("200 Gb/sec (2X NDR)") == 200.0
    assert fc.parse_rate_gbps("25 Gb/sec (1X EDR)") == 25.0
    assert fc.parse_rate_gbps("") is None
    assert fc.parse_rate_gbps("-1 Gb/sec") is None


def test_the_counters_asked_are_the_allowlist_and_only_that():
    assert set(fc.COUNTER_NAMES) == set(fc.JUDGED_COUNTERS) | set(fc.REPORTED_COUNTERS)
    assert {n.split("/")[0] for n in fc.COUNTER_NAMES} == {"counters", "hw_counters"}
    assert len(fc.HW_ERROR_COUNTERS) == 11 and len(fc.PORT_COUNTERS) == 5
    assert "hw_counters/rx_write_requests" not in fc.COUNTER_NAMES


def test_the_expected_mtu_is_the_plans():
    assert fc.EXPECTED_MTU == FABRIC_MTU


# -- simulated nodes -------------------------------------------------------


def test_a_healthy_configured_spark_has_nothing_to_say(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    ctx = CheckContext(fabric=RECORD)
    for check_id in ("fabric-ports", "fabric-mtu", "fabric-registry", "fabric-errors"):
        assert check(check_id, node, ctx).status == "ok", check_id


def test_a_port_at_25_gb_is_a_named_warning(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu().with_link_rate("25 Gb/sec (1X EDR)")
    finding = check("fabric-ports", node, CheckContext(fabric=RECORD))
    assert finding.status == "warn"
    assert "rocep1s0f0" in finding.detail and "25 Gb/sec" in finding.detail
    assert (finding.category, finding.tier) == ("fabric", "light")


def test_a_port_that_is_down_names_the_cage_when_the_registry_names_it(tmp_path):
    node = node_of(tmp_path).with_port_down("rocep1s0f1")
    finding = check("fabric-ports", node, CheckContext(fabric=RECORD))
    assert finding.status == "warn"
    assert "rocep1s0f1 (enp1s0f1np1) is not ACTIVE" in finding.detail
    # An uncabled twin the registry does not name is not a fault.
    bare = CheckContext(fabric=FabricRecord(ethernet_interface="enp1s0f0np0"))
    assert check("fabric-ports", node, bare).status == "ok"


def test_an_mtu_of_1500_on_a_configured_fabric_is_a_warning(tmp_path):
    node = node_of(tmp_path).with_mtu_mismatch(1500, "rocep1s0f1")
    finding = check("fabric-mtu", node, CheckContext(fabric=RECORD))
    assert finding.status == "warn"
    assert "enp1s0f1np1 has MTU 1500" in finding.detail
    assert finding.verdict == "needs-a-decision"
    assert "disruptive" in finding.remedy


def test_the_mtu_is_not_judged_before_a_fabric_is_recorded(tmp_path):
    node = node_of(tmp_path)  # 1500 everywhere: an unconfigured port
    assert check("fabric-mtu", node, CheckContext()) is None
    assert check("fabric-mtu", node, CheckContext(fabric=FabricRecord())) is None


def test_a_renamed_netdev_is_found_by_the_registry_check(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    record = FabricRecord(
        "enP2p1s0f0np0", ("rocep1s0f0", "rocep9s0f0"), ("192.168.100.99",), ()
    )
    finding = check("fabric-registry", node, CheckContext(fabric=record))
    assert finding.status == "warn"
    assert "enP2p1s0f0np0 is not on the node" in finding.detail
    assert "rocep9s0f0 is not on the node" in finding.detail
    assert "192.168.100.99 is not held" in finding.detail


def test_no_fabric_record_means_no_registry_finding(tmp_path):
    assert check("fabric-registry", node_of(tmp_path), CheckContext()) is None


def test_applies_runs_before_any_command_so_an_unreachable_node_reports_nothing():
    for check_id in ("fabric-ports", "fabric-mtu", "fabric-errors", "fabric-registry"):
        spec = dc.check_for(check_id)
        assert not spec.applies(CheckContext()), check_id
        assert not spec.applies(CheckContext(fabric=FabricRecord())), check_id
        assert spec.applies(CheckContext(fabric=RECORD)), check_id
    links = SimpleNamespace(roce_links=[object()])
    assert dc.check_for("fabric-ports").applies(CheckContext(facts=links))


@pytest.mark.asyncio
async def test_a_read_that_cannot_run_is_not_asked_when_nothing_applies():
    asked: list[list[str]] = []

    async def ask(request):
        asked.append(request.checks)
        return diagnosis.unreachable(request.checks, "no agent")

    report = doctor.DoctorReport(node_id="n")
    await doctor._check_catalogue(SimpleNamespace(name="x"), report, ask)
    assert [f for f in report.findings if f.check.startswith("fabric-")] == []
    assert not {"fabric", "fabric_counters", "fabric_peers"} & set(asked[0])


def test_a_workstation_has_no_rdma_devices_and_says_nothing(tmp_path):
    node = node_of(tmp_path, profile=profiles.WORKSTATION)
    for name in ("fabric", "fabric_counters", "versions"):
        spec = next(c for c in dc.CHECKS if c.read == name)
        reads = read(node, spec, CheckContext(fabric=RECORD))
        assert reads.reachable
        assert not reads.rows_of("port")


def test_the_evaluator_reads_an_unanswered_read_as_unknown():
    finding = dc.evaluate_reads(
        dc.check_for("fabric-errors"),
        Reads(status="unknown", reason="unmeasured"),
        CheckContext(fabric=RECORD),
        channel="agent",
    )
    assert finding.status == "unknown"


def test_a_ping_uses_the_mtu_of_the_port_holding_the_targets_subnet(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    node._write_mtu("enp1s0f1np1", 1500)  # the other cable is the small one
    node.fabric_peers.update({"192.168.100.12", "192.168.101.12"})
    ok_path = check("fabric-peer", node, CheckContext(fabric=RECORD))
    assert ok_path.status == "ok"
    small = FabricRecord(
        RECORD.ethernet_interface,
        RECORD.infiniband_interfaces,
        RECORD.addresses,
        ("192.168.101.12",),
    )
    tiny = check("fabric-peer", node, CheckContext(fabric=small))
    assert tiny.status == "unknown" and "message too long" in tiny.detail


def test_a_node_with_no_rdma_hardware_produces_nothing(tmp_path):
    node = node_of(tmp_path, profile=profiles.WORKSTATION)
    ctx = CheckContext(fabric=RECORD)
    for check_id in ("fabric-ports", "fabric-mtu", "fabric-errors"):
        assert check(check_id, node, ctx) is None, check_id


# -- the delta -------------------------------------------------------------


def test_with_no_baseline_zero_counters_are_ok(tmp_path):
    finding = check("fabric-errors", node_of(tmp_path), CheckContext(fabric=RECORD))
    assert finding.status == "ok"
    assert "every error counter reads zero" in finding.detail


def test_with_no_baseline_nonzero_absolutes_are_a_note_not_a_green_ok(tmp_path):
    node = node_of(tmp_path).with_rdma_counter("link_downed", 4)
    finding = check("fabric-errors", node, CheckContext(fabric=RECORD))
    assert finding.status == "unknown"
    assert "no recent reading to compare with" in finding.detail
    assert "rocep1s0f0/1/counters/link_downed=4" in finding.detail
    assert finding.readings["rocep1s0f0/1/counters/link_downed"] == 4.0


def test_a_climbing_counter_is_a_warning_naming_it(tmp_path):
    node = node_of(tmp_path)
    first = check("fabric-errors", node, CheckContext(fabric=RECORD))
    node.with_rdma_counter("link_downed", 3)
    node.with_rdma_counter("symbol_error", 2)
    second = check(
        "fabric-errors", node, CheckContext(fabric=RECORD, previous=first.readings)
    )
    assert second.status == "warn"
    assert "rocep1s0f0/1/counters/link_downed +3" in second.detail
    assert "rocep1s0f0/1/counters/symbol_error +2" in second.detail
    again = check(
        "fabric-errors", node, CheckContext(fabric=RECORD, previous=second.readings)
    )
    assert again.status == "ok"


def test_only_the_hard_link_errors_are_judged_and_everything_else_is_reported(tmp_path):
    assert {c.split("/")[1] for c in fc.JUDGED_COUNTERS} == {
        "link_downed",
        "symbol_error",
        "port_rcv_errors",
        "local_link_integrity_errors",
        "excessive_buffer_overrun_errors",
    }
    assert all(c.startswith("counters/") for c in fc.JUDGED_COUNTERS)
    node = node_of(tmp_path)
    first = check("fabric-errors", node, CheckContext(fabric=RECORD))
    for name in ("port_xmit_discards",):
        node.with_rdma_counter(name, 40)
    for name in ("out_of_buffer", "packet_seq_err", "implied_nak_seq_err"):
        node.with_rdma_counter(name, 40, hw=True)
    second = check(
        "fabric-errors", node, CheckContext(fabric=RECORD, previous=first.readings)
    )
    assert second.status == "ok"
    for name in ("port_xmit_discards", "out_of_buffer", "packet_seq_err"):
        assert f"{name}=40" in second.detail


def test_an_empty_previous_reading_is_no_baseline(tmp_path):
    node = node_of(tmp_path).with_rdma_counter("link_downed", 2)
    finding = check("fabric-errors", node, CheckContext(fabric=RECORD, previous={}))
    assert (
        finding.status == "unknown"
        and "no recent reading to compare with" in finding.detail
    )


def test_a_negative_delta_is_a_counter_reset_and_unknown(tmp_path):
    node = node_of(tmp_path).with_rdma_counter("link_downed", 1)
    before = {"rocep1s0f0/1/counters/link_downed": 9.0}
    finding = check("fabric-errors", node, CheckContext(fabric=RECORD, previous=before))
    assert finding.status == "unknown"
    assert "went backwards" in finding.detail


def test_ecn_counters_are_reported_and_never_judged(tmp_path):
    node = node_of(tmp_path)
    first = check("fabric-errors", node, CheckContext(fabric=RECORD))
    node.with_rdma_counter("np_cnp_sent", 5000, hw=True)
    second = check(
        "fabric-errors", node, CheckContext(fabric=RECORD, previous=first.readings)
    )
    assert second.status == "ok"
    assert "np_cnp_sent=5000" in second.detail


# -- the peer --------------------------------------------------------------


def test_the_peer_check_asks_for_the_peers_by_address_not_by_command(tmp_path):
    spec = dc.check_for("fabric-peer")
    assert fc.peers_of(CheckContext(fabric=RECORD)) == ("192.168.100.12",)
    assert not spec.applies(CheckContext())
    assert spec.tier == "full"
    assert spec.read == "fabric_peers"


def test_a_peer_answers_when_the_path_carries_a_jumbo_frame(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    node.fabric_peers.add("192.168.100.12")
    assert check("fabric-peer", node, CheckContext(fabric=RECORD)).status == "ok"


def test_a_lost_peer_warns_and_any_other_ping_failure_is_unknown(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    lost = check("fabric-peer", node, CheckContext(fabric=RECORD))
    assert lost.status == "warn" and "192.168.100.12" in lost.detail
    node.with_mtu_mismatch(1500)
    node.fabric_peers.add("192.168.100.12")
    big = check("fabric-peer", node, CheckContext(fabric=RECORD))
    assert big.status == "unknown" and "message too long" in big.detail


def test_the_peers_asked_are_capped_so_the_check_has_a_time_bound():
    many = FabricRecord(
        "e",
        ("d",),
        ("192.168.100.11",),
        tuple(f"192.168.100.{n}" for n in range(12, 22)),
    )
    assert len(fc.peers_of(CheckContext(fabric=many))) == fc.MAX_PEERS


def test_only_ipv4_addresses_are_ever_sent_as_peers():
    junk = FabricRecord("e", ("d",), ("192.168.100.11",), ("$(id)", "192.168.100.12"))
    assert fc.peers_of(CheckContext(fabric=junk)) == ("192.168.100.12",)
    for bad in ("x", "1.2.3.4; reboot", "$(id)", "", "fe80::1", "1.2.3"):
        junk = FabricRecord("e", ("d",), ("192.168.100.11",), (bad,))
        assert fc.peers_of(CheckContext(fabric=junk)) == (), bad


def test_a_down_port_is_found_by_netdev_or_address_or_by_nothing_being_up(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    for dev in node.signals.ports:
        node.with_port_down(dev)
    # By netdev, not by device name: the registry names a different device.
    by_netdev = FabricRecord("enp1s0f0np0", ("rocepX",), (), ())
    found = check("fabric-ports", node, CheckContext(fabric=by_netdev))
    assert found.status == "warn" and "enp1s0f0np0" in found.detail
    by_address = FabricRecord("", ("rocepX",), ("192.168.101.11",), ())
    found = check("fabric-ports", node, CheckContext(fabric=by_address))
    assert "enp1s0f1np1" in found.detail
    nothing_up = FabricRecord("", ("rocepX",), (), ())
    found = check("fabric-ports", node, CheckContext(fabric=nothing_up))
    assert found.status == "warn" and "no RoCE port is ACTIVE" in found.detail


def test_a_link_local_address_first_does_not_hide_the_recorded_one(tmp_path):
    node = node_of(tmp_path).with_mtu_mismatch(1500, "rocep1s0f0")
    node.addresses["enp1s0f0np0"] = "169.254.7.7/16,192.168.100.11/24"
    ctx = CheckContext(fabric=RECORD)
    assert check("fabric-mtu", node, ctx).status == "warn"
    assert "enp1s0f0np0 has MTU 1500" in check("fabric-mtu", node, ctx).detail
    node.with_fabric_mtu()
    assert check("fabric-registry", node, ctx).status == "ok"


def test_twin_devices_sharing_a_netdev_are_named_once(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu()
    node.signals.ports["roceP2p1s0f0"] = "enp1s0f0np0"
    node.with_link_rate("25 Gb/sec (1X EDR)", "rocep1s0f0")
    node.with_link_rate("25 Gb/sec (1X EDR)", "roceP2p1s0f0")
    ports = check("fabric-ports", node, CheckContext(fabric=RECORD))
    assert ports.detail.count("25 Gb/sec") == 1
    node.with_mtu_mismatch(1500, "rocep1s0f0")
    node.addresses["enp1s0f0np0"] = "192.168.100.11/24"
    mtu = check("fabric-mtu", node, CheckContext(fabric=RECORD))
    assert mtu.detail.count("enp1s0f0np0 has MTU") == 1


# -- fleet-skew ------------------------------------------------------------


def versions_of(node) -> Reads:
    return read(node, dc.check_for("versions"))


def test_a_pair_with_different_kernels_is_skew_on_both_nodes(tmp_path):
    fleet = skewed_pair(tmp_path)
    readings = {
        "a": {"versions": versions_of(fleet["10.0.0.1"])},
        "b": {"versions": versions_of(fleet["10.0.0.2"])},
    }
    (found,) = evaluate_fleet(readings, dc.FLEET_CHECKS)
    assert found.node_ids == ("a", "b")
    finding = found.finding
    assert (finding.check, finding.status, finding.verdict) == (
        "fleet-skew",
        "warn",
        "needs-a-decision",
    )
    assert "kernel: a=6.17.0-1021-nvidia, b=7.0.0-1019-nvidia" in finding.detail
    assert "driver: a=580.95.05, b=590.10.01" in finding.detail
    assert finding.category == "host"


def test_firmware_and_runtime_skew_is_in_the_table(tmp_path):
    a, b = node_of(tmp_path, "a"), node_of(tmp_path, "b", "10.1.0.2")
    b.signals.ethtool_driver["enp1s0f0np0"] = {"firmware-version": "28.46.0001"}
    b.docker_version = "29.0.0"
    readings = {"a": {"versions": versions_of(a)}, "b": {"versions": versions_of(b)}}
    (found,) = evaluate_fleet(readings, dc.FLEET_CHECKS)
    assert (
        "firmware: a=28.45.1020 (NVD0000000033), b=28.46.0001" in found.finding.detail
    )
    assert "runtime:" in found.finding.detail


def test_matching_nodes_and_a_lone_node_have_no_skew(tmp_path):
    a, b = node_of(tmp_path, "a"), node_of(tmp_path, "b", "10.1.0.2")
    both = {"a": {"versions": versions_of(a)}, "b": {"versions": versions_of(b)}}
    assert evaluate_fleet(both, dc.FLEET_CHECKS) == []
    assert evaluate_fleet({"a": both["a"]}, dc.FLEET_CHECKS) == []


def test_a_node_with_no_readings_is_dropped_before_counting_and_attaching(tmp_path):
    a, b = skewed_pair(tmp_path)["10.0.0.1"], skewed_pair(tmp_path / "x")["10.0.0.2"]
    gone = Reads(reachable=False, error="no agent")
    # One readable node and one that was not: nothing to differ from.
    assert (
        evaluate_fleet(
            {"a": {"versions": versions_of(a)}, "b": {"versions": gone}},
            dc.FLEET_CHECKS,
        )
        == []
    )
    # Three nodes, one unreadable: the finding names only the two read.
    readings = {
        "a": {"versions": versions_of(a)},
        "b": {"versions": versions_of(b)},
        "c": {"versions": gone},
    }
    (found,) = evaluate_fleet(readings, dc.FLEET_CHECKS)
    assert found.node_ids == ("a", "b")


def test_a_node_that_could_not_be_asked_is_not_a_difference(tmp_path):
    a, b = node_of(tmp_path, "a"), node_of(tmp_path, "b", "10.1.0.2")
    gone = Reads(reachable=False, error="no agent")
    readings = {
        "a": {"versions": versions_of(a)},
        "b": {"versions": gone},
        "c": {"versions": versions_of(b)},
    }
    assert evaluate_fleet(readings, dc.FLEET_CHECKS) == []


# -- the doctor ------------------------------------------------------------


def asker_for(node, asked: list):
    async def ask(request):
        asked.append(request)
        answer = node_diagnosis.answer(request.to_pb(), node, USER)
        return diagnosis.reads_of(answer, request.checks)

    return ask


@pytest.mark.asyncio
async def test_the_doctor_runs_the_fabric_checks_in_one_agent_call(tmp_path):
    node = node_of(tmp_path).with_fabric_mtu().with_link_rate("25 Gb/sec (1X EDR)")
    asked: list = []
    report = doctor.DoctorReport(node_id="n")
    entry = SimpleNamespace(name="peer")
    left, _ = await doctor._check_catalogue(
        entry, report, asker_for(node, asked), fabric=RECORD
    )
    assert left == {}
    assert report.get("fabric-ports").status == "warn"
    assert report.get("fabric-mtu").status == "ok"
    assert report.get("fabric-errors").status == "ok"
    assert report.get("versions").status == "ok"
    assert len(asked) == 1
    assert asked[0].checks.count("fabric") == 1


@pytest.mark.asyncio
async def test_a_workstation_report_holds_no_fabric_finding(tmp_path):
    node = node_of(tmp_path, profile=profiles.WORKSTATION)
    report = doctor.DoctorReport(node_id="n")
    await doctor._check_catalogue(
        SimpleNamespace(name="w"), report, asker_for(node, [])
    )
    assert not [f for f in report.findings if f.check.startswith("fabric-")]


def test_no_fabric_check_asks_for_a_login():
    for spec in dc.FABRIC_CHECKS:
        assert spec.read in diagnosis.READS, spec.id
