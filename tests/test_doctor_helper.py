"""The doctor's helper findings (#303): one per unit, over #249's simulated helper.

Pinned here: each state of each unit produces its own finding (a RUNNING
``serve`` beside a STOPPED ``actions`` is two findings, not one); what a node
loses is named; unknown is never absent; the remedy follows where the doctor
stands (SSH, a join-enrolled node, the control node); and a running unit whose
digest is not the packaged one is out of date.
"""

from __future__ import annotations

import pytest

from spark_pulse.agent import bundle
from spark_pulse.agent.doctor_checks import (
    FIXABLE,
    HELPER_CHECK_IDS,
    NEEDS_HUMAN,
    evaluate_helper,
)
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper

ADDRESS = "10.9.8.7"

STATES = ("RUNNING", "ABSENT", "STOPPED", "INCOMPATIBLE", "REFUSED", "UNKNOWN")


@pytest.fixture(autouse=True)
def _clean():
    profiles.reset()
    helper_sim.reset()
    yield
    profiles.reset()
    helper_sim.reset()


def read(profile=profiles.SPARK_WITH_HELPER, **units):
    profiles.use(ADDRESS, profile)
    svc = MockDockerService()
    svc.address = ADDRESS
    for unit, state in units.items():
        svc.set_helper_unit(unit.upper(), state)
    return helper.status(object(), lambda node: svc)


def findings(report, **kwargs):
    return {
        f.check: f
        for f in evaluate_helper(report.units, reason=report.reason, **kwargs)
    }


@pytest.mark.parametrize("state", [s for s in STATES if s != "UNKNOWN"])
@pytest.mark.parametrize("unit", helper.UNITS)
def test_each_state_of_each_unit_has_its_own_finding(unit, state):
    other = "ACTIONS" if unit == "SERVE" else "SERVE"
    report = read(**{unit: state, other: "RUNNING"})
    found = findings(report, ssh=True)
    mine, theirs = found[HELPER_CHECK_IDS[unit]], found[HELPER_CHECK_IDS[other]]
    assert theirs.status == "ok"
    assert (mine.channel, mine.category, mine.tier) == ("agent", "agent", "light")
    if state == "RUNNING":
        assert mine.status == "ok"
        assert "running" in mine.detail
        assert mine.verdict != FIXABLE
    else:
        assert mine.status == "warn"
        assert "this node loses" in mine.detail
        assert mine.verdict == FIXABLE
        assert "install" in mine.remedy


def test_serve_running_beside_actions_stopped_reads_as_two_findings():
    found = findings(read(serve="RUNNING", actions="STOPPED"), ssh=True)
    assert found["helper-serve"].status == "ok"
    assert found["helper-actions"].status == "warn"
    assert "compaction" in found["helper-actions"].detail
    assert "stopped" in found["helper-actions"].detail


def test_serve_down_names_what_it_costs():
    found = findings(read(serve="ABSENT", actions="RUNNING"), ssh=True)
    assert "eBPF" in found["helper-serve"].detail
    assert "not installed" in found["helper-serve"].detail


def test_a_running_unit_reports_its_version():
    found = findings(read())
    assert found["helper-serve"].detail.startswith("the serve helper unit is running (")


def test_an_agent_too_old_to_ask_is_unknown_with_the_reason_never_absent():
    report = read(profiles.SPARK)  # both units UNKNOWN: no helper ops
    found = findings(report)
    for check in HELPER_CHECK_IDS.values():
        assert found[check].status == "unknown"
        assert "older than the helper protocol" in found[check].detail
        assert "not installed" not in found[check].detail


def test_the_remedy_follows_where_the_doctor_stands():
    report = read(serve="ABSENT", actions="ABSENT")
    peer = findings(report, ssh=True)["helper-serve"]
    assert (peer.verdict, peer.remedy) == (
        FIXABLE,
        "re-run the helper install over SSH",
    )

    joined = findings(report, ssh=False)["helper-serve"]
    assert joined.verdict == NEEDS_HUMAN
    assert "--helper" in joined.remedy and "join" in joined.remedy

    control = findings(report, ssh=False, control_node=True)["helper-serve"]
    assert control.verdict == NEEDS_HUMAN
    assert "spark-pulse install-helper" in control.remedy


def test_a_running_unit_that_is_not_the_packaged_helper_is_out_of_date():
    report = read()
    out = findings(report, ssh=True, current=lambda unit: False)["helper-serve"]
    assert out.status == "warn"
    assert "out of date" in out.detail
    assert out.verdict == FIXABLE

    current = findings(report, ssh=True, current=lambda unit: True)["helper-serve"]
    assert current.status == "ok"
    # Nothing packaged to compare against: no judgement.
    assert findings(report, ssh=True, current=None)["helper-serve"].status == "ok"


def test_a_digest_is_judged_against_the_packaged_one_for_the_nodes_platform(
    monkeypatch,
):
    digest = read().unit("SERVE").binary_sha256
    monkeypatch.setattr(
        bundle, "helper_digests", lambda: {"aarch64-unknown-linux-gnu": digest}
    )
    assert bundle.is_helper_current(digest, "linux/arm64")
    monkeypatch.setattr(
        bundle, "helper_digests", lambda: {"aarch64-unknown-linux-gnu": "0" * 64}
    )
    assert not bundle.is_helper_current(digest, "linux/arm64")


# ── Through the doctor, on a node with an agent ─────────────────────────────

from pathlib import Path  # noqa: E402

from spark_pulse.agent import bootstrap, doctor  # noqa: E402
from spark_pulse.agent.doctor import diagnose, treat  # noqa: E402
from spark_pulse.agent.operations import NodeOperations  # noqa: E402
from tests.agent_bootstrap_fixtures import make_node  # noqa: E402
from tests.test_agent_doctor import access, install  # noqa: E402


def _helper_says(monkeypatch, profile=profiles.SPARK_WITH_HELPER, **units):
    async def get_helper_status(self):
        profiles.use(ADDRESS, profile)
        svc = MockDockerService()
        svc.address = ADDRESS
        for unit, state in units.items():
            svc.set_helper_unit(unit.upper(), state)
        return svc.get_helper_status()

    monkeypatch.setattr(NodeOperations, "get_helper_status", get_helper_status)
    # A helper build is shipped for the node, so an install can change it.
    monkeypatch.setattr(
        doctor, "_shipped_helper_path", lambda platform: Path("/shipped")
    )


@pytest.mark.asyncio
async def test_the_doctor_reports_each_unit_and_a_healthy_pair_is_healthy(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "ok"
    assert found.get("helper-actions").status == "ok"
    assert found.healthy

    _helper_says(monkeypatch, serve="RUNNING", actions="STOPPED")
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "ok"
    stopped = found.get("helper-actions")
    assert (stopped.status, stopped.verdict) == ("warn", FIXABLE)
    assert not found.healthy


@pytest.mark.asyncio
async def test_an_old_agent_is_unknown_and_does_not_make_the_node_unhealthy(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, profiles.SPARK)  # both UNKNOWN: "command carries no op"
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "unknown"
    assert found.get("helper-actions").status == "unknown"


@pytest.mark.asyncio
async def test_a_node_with_no_ssh_user_gets_the_join_remedy_and_no_repair(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="ABSENT", actions="ABSENT")
    found = await diagnose(agent_server, report.node_id)
    finding = found.get("helper-serve")
    assert finding.verdict == NEEDS_HUMAN
    assert "--helper" in finding.remedy


@pytest.mark.asyncio
async def test_treating_reinstalls_the_helper_once_for_both_units(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="ABSENT", actions="ABSENT")

    installs: list[str] = []

    async def fake_install(session, runner, caps, paths, install_report, *args):
        installs.append(caps.user)
        install_report.helper = {"status": "installed", "reason": ""}

    monkeypatch.setattr(bootstrap, "_install_helper", fake_install)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        reverify=False,
    )
    assert len(installs) == 1
    repairs = [r for r in treated.repairs if r.check.startswith("helper-")]
    assert [r.applied for r in repairs] == [True, True]
    assert repairs[0].action == "install the helper"


@pytest.mark.asyncio
async def test_a_failed_helper_install_is_reported_not_raised(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")

    async def fake_install(session, runner, caps, paths, install_report, *args):
        install_report.helper = {"status": "skipped", "reason": "no root"}

    monkeypatch.setattr(bootstrap, "_install_helper", fake_install)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        reverify=False,
    )
    (repair,) = [r for r in treated.repairs if r.check == "helper-serve"]
    assert not repair.applied and "no root" in repair.detail


# ── Review fixes ────────────────────────────────────────────────────────────


def test_a_running_unit_with_no_digest_is_not_called_out_of_date():
    report = read()
    unit = report.unit("SERVE")
    from dataclasses import replace

    blank = replace(unit, binary_sha256="")
    (found,) = evaluate_helper([blank], current=lambda u: False, ssh=True)
    assert found.status == "ok"
    assert "digest was not reported" in found.detail
    assert "()" not in found.detail


def test_a_helper_newer_than_the_shipped_one_is_for_a_person_to_force():
    from dataclasses import replace

    unit = replace(read().unit("SERVE"), version="9.9.9")
    (found,) = evaluate_helper(
        [unit], current=lambda u: False, ssh=True, shipped_version="1.2.3"
    )
    assert found.status == "warn" and found.verdict == NEEDS_HUMAN
    assert "force_helper" in found.remedy
    (control,) = evaluate_helper(
        [unit],
        current=lambda u: False,
        control_node=True,
        shipped_version="1.2.3",
    )
    assert "install-helper --force" in control.remedy
    # Older than shipped: an install changes it, so it is fixable.
    (older,) = evaluate_helper(
        [replace(unit, version="1.0.0")],
        current=lambda u: False,
        ssh=True,
        shipped_version="1.2.3",
    )
    assert older.verdict == FIXABLE


def test_unknown_findings_name_both_units():
    from spark_pulse.agent.doctor_checks import unknown_helper_findings

    found = unknown_helper_findings("nope")
    assert [f.check for f in found] == ["helper-serve", "helper-actions"]
    assert {f.status for f in found} == {"unknown"}


@pytest.mark.asyncio
async def test_a_failure_reading_the_helper_never_ends_the_doctor(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    async def boom(self):
        raise KeyError("an unexpected bug")

    monkeypatch.setattr(NodeOperations, "get_helper_status", boom)
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    for check in ("helper-serve", "helper-actions"):
        finding = found.get(check)
        assert finding.status == "unknown"
        assert "could not be read" in finding.detail
    assert found.get("membership").status == "ok"


@pytest.mark.asyncio
async def test_a_node_whose_agent_is_not_connected_reads_both_unknown(agent_server):
    found = await diagnose(agent_server, "00000000-0000-4000-8000-000000000000")
    for check in ("helper-serve", "helper-actions"):
        assert found.get(check).status == "unknown"
        assert found.get(check).detail == "the agent did not answer"


@pytest.mark.asyncio
async def test_an_unchanged_install_is_not_counted_as_a_repair(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")

    async def fake_install(session, runner, caps, paths, install_report, *args):
        install_report.helper = {"status": "unchanged", "reason": "healthy"}

    monkeypatch.setattr(bootstrap, "_install_helper", fake_install)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        reverify=False,
    )
    (repair,) = [r for r in treated.repairs if r.check == "helper-serve"]
    assert not repair.applied


@pytest.mark.asyncio
async def test_a_repair_counts_only_if_the_finding_clears_on_reverify(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")

    async def fake_install(session, runner, caps, paths, install_report, *args):
        install_report.helper = {"status": "installed", "reason": ""}

    monkeypatch.setattr(bootstrap, "_install_helper", fake_install)
    # The helper still says STOPPED afterwards: the install did not help.
    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    (repair,) = [r for r in treated.repairs if r.check == "helper-serve"]
    assert not repair.applied
    assert "still present" in repair.detail

    # It says RUNNING afterwards: the same install now counts.
    async def fake_install_then_fixed(session, runner, caps, paths, rep, *args):
        rep.helper = {"status": "installed", "reason": ""}
        _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")

    monkeypatch.setattr(bootstrap, "_install_helper", fake_install_then_fixed)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    (repair,) = [r for r in treated.repairs if r.check == "helper-serve"]
    assert repair.applied


def test_no_shipped_build_means_nothing_a_treat_could_do():
    report = read(serve="ABSENT", actions="RUNNING")
    (serve, _) = evaluate_helper(report.units, ssh=True, installable=False)
    assert serve.verdict == NEEDS_HUMAN
    assert "no helper build" in serve.remedy


@pytest.mark.asyncio
async def test_a_failed_install_is_not_attempted_a_second_time_for_the_other_unit(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    _helper_says(monkeypatch, serve="ABSENT", actions="ABSENT")
    calls: list[int] = []

    async def failing(session, runner, caps, paths, install_report, *args):
        calls.append(1)
        install_report.helper = {"status": "failed", "reason": "no root"}

    monkeypatch.setattr(bootstrap, "_install_helper", failing)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        reverify=False,
    )
    assert len(calls) == 1
    assert [r.applied for r in treated.repairs if r.check.startswith("helper-")] == [
        False,
        False,
    ]
