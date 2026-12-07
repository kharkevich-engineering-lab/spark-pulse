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

from spark_pulse.agent import bootstrap  # noqa: E402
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
