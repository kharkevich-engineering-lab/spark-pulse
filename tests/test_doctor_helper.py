"""The doctor's helper findings (#303): one per unit, over #249's simulated helper.

Pinned here: each unit has its own finding (a RUNNING ``serve`` beside a
STOPPED ``actions`` is two); a helper never installed is information, not a
fault; what a node loses is named; unknown is never absent; the remedy follows
where the doctor stands; a digest that is not the packaged one is out of date
and a newer one is for a person to force; and the install is a treat only when
the request names it, one install for both units, judged by a re-check.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from spark_pulse.agent import bootstrap, bundle, doctor
from spark_pulse.agent.doctor import diagnose, treat
from spark_pulse.agent.doctor_checks import (
    FIXABLE,
    HELPER_CHECK_IDS,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    evaluate_helper,
    helper_currency,
    unknown_helper_findings,
)
from spark_pulse.agent.operations import NodeOperations
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper
from tests.agent_bootstrap_fixtures import make_node
from tests.test_agent_doctor import access, install

ADDRESS = "10.9.8.7"

STATES = ("RUNNING", "ABSENT", "STOPPED", "INCOMPATIBLE", "REFUSED")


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
    if "actions" in units:
        units.setdefault("caches", units["actions"])
    for unit, state in units.items():
        svc.set_helper_unit(unit.upper(), state)
    return helper.status(object(), lambda node: svc)


def findings(report, **kwargs):
    return {
        f.check: f
        for f in evaluate_helper(report.units, reason=report.reason, **kwargs)
    }


# ── The pure reading ────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("unit", helper.UNITS)
def test_each_state_of_each_unit_has_its_own_finding(unit, state):
    other = "ACTIONS" if unit == "SERVE" else "SERVE"
    found = findings(read(**{unit: state, other: "RUNNING"}), ssh=True)
    mine, theirs = found[HELPER_CHECK_IDS[unit]], found[HELPER_CHECK_IDS[other]]
    assert theirs.status == "ok" and not theirs.install
    assert (mine.channel, mine.category, mine.tier) == ("agent", "agent", "light")
    if state == "RUNNING":
        assert mine.status == "ok" and not mine.install
        assert "running" in mine.detail
    elif state == "ABSENT":
        # Never installed is a choice, not a fault; it can still be installed.
        assert mine.status == "ok"
        assert mine.verdict == NOTHING_TO_DO
        assert "not installed" in mine.detail and "goes without" in mine.detail
        assert mine.install
    else:
        assert mine.status == "warn"
        assert "this node loses" in mine.detail
        assert (mine.verdict, mine.install) == (FIXABLE, True)
        assert "install" in mine.remedy


def test_serve_running_beside_actions_stopped_reads_as_two_findings():
    found = findings(read(serve="RUNNING", actions="STOPPED"), ssh=True)
    assert found["helper-serve"].status == "ok"
    assert found["helper-actions"].status == "warn"
    assert "compaction" in found["helper-actions"].detail
    assert "stopped" in found["helper-actions"].detail


def test_an_absent_unit_names_what_the_node_goes_without():
    found = findings(read(serve="ABSENT", actions="RUNNING"), ssh=True)
    assert "eBPF" in found["helper-serve"].detail


def test_unsigned_updates_read_ok_and_say_so():
    found = findings(read())
    for name in ("helper-serve", "helper-actions"):
        assert found[name].status == "ok"
        assert found[name].detail.endswith("updates unsigned (allowed by helper.toml)")
    off = findings(
        read(
            profiles.NodeProfile(
                **{
                    **profiles.SPARK_WITH_HELPER.__dict__,
                    "helper_update_mode": "unavailable",
                }
            )
        )
    )
    assert "updates unsigned" not in off["helper-actions"].detail


def test_a_running_unit_reports_its_version():
    found = findings(read())
    assert found["helper-serve"].detail.startswith("the serve helper unit is running (")


def test_an_agent_too_old_to_ask_is_unknown_with_the_reason_never_absent():
    found = findings(read(profiles.SPARK))  # both units UNKNOWN: no helper ops
    for check in HELPER_CHECK_IDS.values():
        assert found[check].status == "unknown"
        assert "older than the helper protocol" in found[check].detail
        assert "not installed" not in found[check].detail


def test_the_remedy_follows_where_the_doctor_stands():
    report = read(serve="STOPPED", actions="STOPPED")
    peer = findings(report, ssh=True)["helper-serve"]
    assert (peer.verdict, peer.remedy) == (
        FIXABLE,
        "re-run the helper install over SSH",
    )
    joined = findings(report, ssh=False)["helper-serve"]
    assert (joined.verdict, joined.install) == (NEEDS_HUMAN, False)
    assert "--helper" in joined.remedy and "join" in joined.remedy
    control = findings(report, ssh=True, control_node=True)["helper-serve"]
    assert (control.verdict, control.install) == (NEEDS_HUMAN, False)
    assert "spark-pulse install-helper" in control.remedy


def test_no_shipped_build_means_nothing_a_treat_could_do():
    report = read(serve="STOPPED", actions="RUNNING")
    serve = findings(report, ssh=True, installable=False)["helper-serve"]
    assert (serve.verdict, serve.install) == (NEEDS_HUMAN, False)
    assert "no helper build" in serve.remedy


def test_a_running_unit_that_is_not_the_packaged_helper_is_out_of_date():
    report = read()
    out = findings(report, ssh=True, current=lambda unit: False)["helper-serve"]
    assert (out.status, out.verdict, out.install) == ("warn", FIXABLE, True)
    assert "out of date" in out.detail
    ok = findings(report, ssh=True, current=lambda unit: True)["helper-serve"]
    assert ok.status == "ok"
    # Nothing packaged to compare against: no judgement.
    assert findings(report, ssh=True, current=None)["helper-serve"].status == "ok"


def test_a_running_unit_with_no_digest_is_not_called_out_of_date():
    blank = replace(read().unit("SERVE"), binary_sha256="")
    (found,) = evaluate_helper([blank], current=lambda u: False, ssh=True)
    assert found.status == "ok"
    assert "digest was not reported" in found.detail
    assert "()" not in found.detail


def test_a_helper_newer_than_the_shipped_one_is_for_a_person_to_force():
    unit = replace(read().unit("SERVE"), version="9.9.9")
    (found,) = evaluate_helper(
        [unit], current=lambda u: False, ssh=True, shipped_version="1.2.3"
    )
    assert (found.status, found.verdict, found.install) == ("warn", NEEDS_HUMAN, False)
    assert "force_helper" in found.remedy
    (control,) = evaluate_helper(
        [unit], current=lambda u: False, control_node=True, shipped_version="1.2.3"
    )
    assert "install-helper --force" in control.remedy
    (older,) = evaluate_helper(
        [replace(unit, version="1.0.0")],
        current=lambda u: False,
        ssh=True,
        shipped_version="1.2.3",
    )
    assert older.verdict == FIXABLE


def test_currency_says_how_a_unit_stands_against_the_shipped_helper():
    unit = read().unit("SERVE")
    assert helper_currency(unit, None) == ""
    assert helper_currency(unit, lambda u: True) == "current"
    assert helper_currency(unit, lambda u: False) == "out_of_date"
    assert (
        helper_currency(replace(unit, version="9.0.0"), lambda u: False, "1.0.0")
        == "newer"
    )
    assert (
        helper_currency(replace(unit, binary_sha256=""), lambda u: False)
        == "unreported"
    )
    assert helper_currency(replace(unit, state="STOPPED"), lambda u: False) == ""


def test_unknown_findings_name_both_units():
    found = unknown_helper_findings("nope")
    assert [f.check for f in found] == [
        "helper-serve",
        "helper-actions",
        "helper-caches",
    ]
    assert {f.status for f in found} == {"unknown"}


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


def test_a_platform_is_judged_by_its_own_builds_never_the_control_planes(monkeypatch):
    # The control plane ships an arm64 helper only.
    monkeypatch.setattr(
        bundle,
        "helper_binary",
        lambda target: Path("/built") if target.startswith("aarch64") else None,
    )
    assert doctor._shipped_helper_path("linux/arm64") is not None
    assert doctor._shipped_helper_path("linux/amd64") is None
    assert not doctor._helper_installable("linux/amd64")
    assert doctor._shipped_helper_path("linux/riscv64") is None
    # A platform nobody reported is unknown: not a build, not "no build", and
    # no version to compare against.
    assert doctor._shipped_helper_path("") is None
    assert doctor._helper_installable("")
    assert doctor._shipped_helper_version("") == ""


def test_no_packaged_helper_for_the_platform_is_no_currency_judgement(monkeypatch):
    digest = "a" * 64
    monkeypatch.setattr(
        bundle, "helper_digests", lambda: {"aarch64-unknown-linux-gnu": digest}
    )
    monkeypatch.setattr(
        bundle,
        "helper_binary",
        lambda target: Path("/built") if target.startswith("aarch64") else None,
    )
    monkeypatch.setattr(bundle, "helper_version_of", lambda path: "9.9.9")
    unit = replace(read().unit("SERVE"), version="1.0.0", binary_sha256="b" * 64)
    # An x86 peer, an aarch64-only shipment: nothing to compare against.
    current, shipped = doctor.helper_standing("linux/amd64")
    assert (current, shipped) == (None, "")
    found = findings(read(), ssh=True, current=current, shipped_version=shipped)
    assert found["helper-serve"].status == "ok"
    assert not found["helper-serve"].install
    # A platform nobody reported: a newer helper is still not "out of date".
    assert doctor.helper_standing("") == (None, "")
    # The arm64 peer is judged as before.
    current, shipped = doctor.helper_standing("linux/arm64")
    assert helper_currency(unit, current, shipped) == "out_of_date"


def test_versions_are_compared_with_the_installs_own_padded_rule():
    unit = replace(read().unit("SERVE"), version="1.30.0")
    # 1.30.0 and 1.30 are the same release: only the digest differs.
    assert helper_currency(unit, lambda u: False, "1.30") == "out_of_date"
    assert (
        helper_currency(replace(unit, version="1.30.1"), lambda u: False, "1.30")
        == "newer"
    )
    assert (
        helper_currency(replace(unit, version="1.29.9"), lambda u: False, "1.30")
        == "out_of_date"
    )


def test_the_install_is_withdrawn_with_the_reason_where_it_cannot_run():
    report = doctor.DoctorReport(node_id="n")
    report.findings = findings(
        read(serve="STOPPED", actions="RUNNING"), ssh=True
    ).values()
    report.findings = list(report.findings)
    doctor._gate_helper(report, "the agent runs as root")
    serve = report.get("helper-serve")
    assert (serve.verdict, serve.install) == (NEEDS_HUMAN, False)
    assert serve.remedy == "the agent runs as root"
    assert report.get("helper-actions").status == "ok"


# ── Through the doctor, on a node with an agent ─────────────────────────────


def _helper_says(monkeypatch, profile=profiles.SPARK_WITH_HELPER, **units):
    async def get_helper_status(self):
        profiles.use(ADDRESS, profile)
        svc = MockDockerService()
        svc.address = ADDRESS
        if "actions" in units:
            units.setdefault("caches", units["actions"])
        for unit, state in units.items():
            svc.set_helper_unit(unit.upper(), state)
        return svc.get_helper_status()

    monkeypatch.setattr(NodeOperations, "get_helper_status", get_helper_status)
    # A helper build is shipped for the node, so an install can change it.
    monkeypatch.setattr(doctor, "_shipped_helper_path", lambda platform: Path("/built"))
    monkeypatch.setattr(doctor, "_shipped_helper_version", lambda platform: "99.0.0")
    # Nobody waits for a re-check in a test.
    monkeypatch.setattr(doctor, "HELPER_RECHECK_SECONDS", 0)


async def _node(agent_server, agent_fleet, agent_bundle, tmp_path):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    return report.node_id


def _install_says(monkeypatch, status, reason="", then=None):
    calls: list[int] = []

    async def fake(session, runner, caps, paths, install_report, *args):
        calls.append(1)
        install_report.helper = {"status": status, "reason": reason}
        if then:
            then()

    monkeypatch.setattr(bootstrap, "_install_helper", fake)
    return calls


@pytest.mark.asyncio
async def test_the_doctor_reports_each_unit_and_never_installed_is_not_a_fault(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)

    _helper_says(monkeypatch, serve="ABSENT", actions="ABSENT")
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    for check in ("helper-serve", "helper-actions", "helper-caches"):
        assert found.get(check).status == "ok"
        assert found.get(check).install
    assert found.healthy

    _helper_says(monkeypatch, serve="RUNNING", actions="STOPPED")
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "ok"
    stopped = found.get("helper-actions")
    assert (stopped.status, stopped.verdict, stopped.install) == ("warn", FIXABLE, True)
    assert not found.healthy


@pytest.mark.asyncio
async def test_an_old_agent_is_unknown_and_does_not_make_the_node_unhealthy(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, profiles.SPARK)  # both UNKNOWN: "command carries no op"
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "unknown"
    assert found.get("helper-actions").status == "unknown"


@pytest.mark.asyncio
async def test_a_node_with_no_ssh_user_gets_the_join_remedy_and_no_install(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="STOPPED")
    found = await diagnose(agent_server, node_id)
    finding = found.get("helper-serve")
    assert (finding.verdict, finding.install) == (NEEDS_HUMAN, False)
    assert "--helper" in finding.remedy


@pytest.mark.asyncio
async def test_a_failed_login_withdraws_the_install_with_the_reason(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    found = await diagnose(
        agent_server,
        node_id,
        access=bootstrap.NodeAccess(host="10.255.255.1", username="spark"),
        connector=agent_fleet,
    )
    finding = found.get("helper-serve")
    assert (finding.verdict, finding.install) == (NEEDS_HUMAN, False)
    assert "could not reach" in finding.remedy


@pytest.mark.asyncio
async def test_a_failure_reading_the_helper_never_ends_the_doctor(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)

    async def boom(self):
        raise KeyError("an unexpected bug")

    monkeypatch.setattr(NodeOperations, "get_helper_status", boom)
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    for check in ("helper-serve", "helper-actions", "helper-caches"):
        assert found.get(check).status == "unknown"
        assert "could not be read" in found.get(check).detail
    assert found.get("membership").status == "ok"


@pytest.mark.asyncio
async def test_a_node_whose_agent_is_not_connected_reads_both_unknown(agent_server):
    found = await diagnose(agent_server, "00000000-0000-4000-8000-000000000000")
    for check in ("helper-serve", "helper-actions", "helper-caches"):
        assert found.get(check).status == "unknown"
        assert found.get(check).detail == "the agent did not answer"


@pytest.mark.asyncio
async def test_a_packaged_digest_that_does_not_match_is_out_of_date_through_diagnose(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch)
    both = {
        t: "0" * 64 for t in ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu")
    }
    monkeypatch.setattr(bundle, "helper_digests", lambda: both)
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    out = found.get("helper-serve")
    assert out.status == "warn" and "out of date" in out.detail
    assert out.install

    # The packaged digest is the running one: current.
    running = read().unit("SERVE").binary_sha256
    same = {t: running for t in both}
    monkeypatch.setattr(bundle, "helper_digests", lambda: same)
    found = await diagnose(
        agent_server, node_id, access=access(), connector=agent_fleet
    )
    assert found.get("helper-serve").status == "ok"


# ── The install is a treat only when it is named ────────────────────────────


@pytest.mark.asyncio
async def test_the_generic_repair_never_installs_the_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="ABSENT")
    calls = _install_says(monkeypatch, "installed")
    treated = await treat(
        agent_server, node_id, access=access(), connector=agent_fleet, reverify=False
    )
    assert calls == []
    assert not [r for r in treated.repairs if r.check == "helper"]


@pytest.mark.asyncio
async def test_naming_the_helper_installs_it_once_for_both_units_and_rechecks(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="ABSENT", actions="ABSENT")
    calls = _install_says(
        monkeypatch,
        "installed",
        then=lambda: _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING"),
    )
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
    )
    assert len(calls) == 1
    (done,) = [r for r in treated.repairs if r.check == "helper"]
    assert (done.action, done.applied) == ("install the helper", True)
    # The install and the re-check are two things.
    rechecks = {r.check: r for r in treated.repairs if r.action == "re-check"}
    assert set(rechecks) == {
        "helper-serve",
        "helper-actions",
        "helper-caches",
    }
    assert all(r.applied for r in rechecks.values())


@pytest.mark.asyncio
async def test_the_recheck_waits_for_a_unit_that_is_slow_to_answer(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    _install_says(monkeypatch, "installed")
    waits: list[float] = []

    async def sleeping(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")

    monkeypatch.setattr(doctor, "_sleep", sleeping)
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
    )
    assert len(waits) == 2
    assert treated.get("helper-serve").status == "ok"
    (check,) = [
        r
        for r in treated.repairs
        if (r.check, r.action) == ("helper-serve", "re-check")
    ]
    assert check.applied


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, reason",
    [("unchanged", "already installed and healthy"), ("failed", "no root")],
)
async def test_an_install_that_did_not_install_is_not_retried_or_rechecked(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch, status, reason
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    _install_says(monkeypatch, status, reason)
    waits: list[float] = []

    async def sleeping(seconds):
        waits.append(seconds)

    monkeypatch.setattr(doctor, "_sleep", sleeping)
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
    )
    (done,) = [r for r in treated.repairs if r.check == "helper"]
    if status == "unchanged":
        # Its own wording, not a failed repair, and no install left on offer.
        assert done.applied and "already current" in done.detail
        assert not any(f.install for f in treated.findings)
    else:
        assert not done.applied
    assert waits == []
    assert not [r for r in treated.repairs if r.action == "re-check"]


@pytest.mark.asyncio
async def test_sudo_is_asked_for_a_helper_request_only_where_an_install_is_offered(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    asked: list[str] = []

    async def prompt(question):
        asked.append(question)
        return "pw"

    _install_says(monkeypatch, "installed")
    _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")
    await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=prompt,
        install_helper=True,
        reverify=False,
    )
    assert asked == []  # nothing offered, nothing to elevate

    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=prompt,
        install_helper=True,
        reverify=False,
    )
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_skipped_install_hands_the_finding_to_a_person_with_its_reason(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="STOPPED", actions="RUNNING")
    _install_says(monkeypatch, "skipped", "no root through systemd")
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
    )
    finding = treated.get("helper-serve")
    assert (finding.verdict, finding.install) == (NEEDS_HUMAN, False)
    assert finding.remedy == "no root through systemd"


@pytest.mark.asyncio
async def test_naming_the_helper_where_none_is_offered_says_why(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")
    calls = _install_says(monkeypatch, "installed")
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
        reverify=False,
    )
    assert calls == []
    (note,) = [r for r in treated.repairs if r.check == "helper"]
    assert not note.applied


@pytest.mark.asyncio
async def test_naming_the_helper_where_none_is_offered_opens_no_session(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node_id = await _node(agent_server, agent_fleet, agent_bundle, tmp_path)
    _helper_says(monkeypatch, serve="RUNNING", actions="RUNNING")

    opened: list[int] = []
    real_open = doctor.open_node_session

    async def counting(*args, **kwargs):
        opened.append(1)
        return await real_open(*args, **kwargs)

    monkeypatch.setattr(doctor, "open_node_session", counting)
    real = doctor.diagnose

    async def only_the_helper_matters(*args, **kwargs):
        # Whatever else the node has is not what this test is about.
        report = await real(*args, **kwargs)
        report.findings = [f for f in report.findings if f.status == "ok"]
        return report

    monkeypatch.setattr(doctor, "diagnose", only_the_helper_matters)
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        install_helper=True,
        reverify=False,
    )
    # The diagnosis opened one; the treat itself opened none.
    assert len(opened) == 1
    assert [r.check for r in treated.repairs if r.check.startswith("helper")] == [
        "helper"
    ]


def test_a_timeout_from_the_transport_reads_as_unknown_on_every_python():
    import asyncio

    from spark_pulse.tools import helper as helper_tools

    report = helper_tools.unreadable(asyncio.TimeoutError())
    assert {u.state for u in report.units} == {"UNKNOWN"}


def test_a_treat_names_the_helper_in_apply_beside_the_tunings():
    from fastapi import HTTPException

    from spark_pulse.routers import nodes

    ids = nodes._tuning_ids(
        {"apply": ["helper", "bluetooth"]}, "apply", extra=(nodes.HELPER_INSTALL,)
    )
    assert ids == ["helper", "bluetooth"]
    # `restore` has no such name, and a stranger is refused either way.
    with pytest.raises(HTTPException):
        nodes._tuning_ids({"restore": ["helper"]}, "restore")
    with pytest.raises(HTTPException):
        nodes._tuning_ids({"apply": ["nonsense"]}, "apply", extra=("helper",))


def test_a_helper_with_updates_off_by_roots_choice_is_ok_and_offers_nothing():
    found = findings(
        read(
            profiles.NodeProfile(
                **{
                    **profiles.SPARK_WITH_HELPER.__dict__,
                    "helper_update_mode": "unavailable",
                }
            )
        )
    )
    finding = found["helper-actions"]
    assert finding.status == "ok"
    assert "updates off by root's choice; reinstall to update" in finding.detail
    assert not finding.remedy


def test_a_helper_that_does_not_report_its_mode_is_noted_not_a_fault():
    found = findings(
        read(
            profiles.NodeProfile(
                **{**profiles.SPARK_WITH_HELPER.__dict__, "helper_update_mode": ""}
            )
        )
    )
    assert found["helper-actions"].status == "ok"
    assert "update mode is not reported" in found["helper-actions"].detail
