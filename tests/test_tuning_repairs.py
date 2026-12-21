"""Node tunings and time sync as helper repairs (#308).

The rows against the helper's catalogue, the simulated handlers (the one table
of #249, no second fake), and the doctor changing a tuning through the helper
with no SSH login — with the consequential class held to sign-in being on, and
the SSH path kept as the fallback.
"""

from __future__ import annotations

import dataclasses

import pytest

from spark_pulse.agent import doctor, doctor_repairs, helper_pb2, node_tuning
from spark_pulse.agent.doctor import FIXABLE, NEEDS_HUMAN, treat
from spark_pulse.agent.doctor_repairs import REPAIRS
from spark_pulse.agent.operations import NodeOperations
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper
from tests.agent_bootstrap_fixtures import PASSWORD, make_node, password_prompt
from tests.test_agent_doctor import access, install, mutations
from tests import test_doctor_repairs as base
from tests.test_doctor_repairs import ADDRESS, declaration, sabotage_ssh

# The fixtures of the doctor's repair tests, shared rather than written twice.
_clean = base._clean

CHANGEABLE = [t for t in node_tuning.TUNINGS if not t.advisory]
ALL = list(node_tuning.TUNING_IDS)


def sim(tmp_path):
    """A DGX OS node (units, target, watermark knob) behind a simulated helper."""
    node = make_node(tmp_path, profile=profiles.SPARK_WITH_HELPER)
    profiles.use(ADDRESS, profiles.SPARK_WITH_HELPER)
    helper_sim.bind_node(ADDRESS, node)
    service = MockDockerService()
    service.address = ADDRESS
    return node, (lambda _node: service), service


def request_for(tuning, direction):
    message = (
        helper_pb2.SetConsequentialTuning
        if tuning.consequential
        else helper_pb2.SetTuning
    )
    return message(id=tuning.id, direction=direction)


def state(node):
    return (
        node.default_target,
        {n: (u.enabled, u.active) for n, u in node.system_units.items()},
        node.path("/proc/sys/vm/watermark_boost_factor", "root").read_text()
        + node.path("/proc/sys/vm/swappiness", "root").read_text(),
    )


# ── The rows against the helper's declarations ──────────────────────────────


def test_a_tuning_rows_disruptive_flag_is_its_tunings_and_its_requests():
    for row in doctor_repairs.TUNING_ROWS:
        decl = declaration(row.helper_action)
        assert decl.unit == "ACTIONS" and decl.capabilities == ()
        assert row.disruptive == decl.disruptive, row.id
        assert set(row.helper_args) <= set(
            getattr(helper_pb2, row.helper_action).DESCRIPTOR.fields_by_name
        )
        assert decl.write_paths == (
            "/etc/systemd/system",
            "/etc/sysctl.d",
            "/proc/sys/vm",
        )
    for tuning in node_tuning.TUNINGS:
        row = doctor_repairs.tuning_row(tuning)
        if tuning.advisory:
            assert row is None
            continue
        assert row.disruptive == tuning.consequential, tuning.id
        assert node_tuning.check_name(tuning.id) in row.checks
    covered = [c for row in doctor_repairs.TUNING_ROWS for c in row.checks]
    assert sorted(covered) == sorted(node_tuning.check_name(t.id) for t in CHANGEABLE)
    # A clean-up is never the generic repair's.
    assert not {r.id for r in REPAIRS} & {r.id for r in doctor_repairs.TUNING_ROWS}


# ── The simulated handlers ──────────────────────────────────────────────────


@pytest.mark.parametrize("tuning", CHANGEABLE, ids=lambda t: t.id)
def test_every_tuning_round_trips_through_the_simulated_helper(tmp_path, tuning):
    node, services, _ = sim(tmp_path)
    before = state(node)
    done = helper.invoke(object(), request_for(tuning, "apply"), services=services)
    assert done.id == tuning.id and done.direction == "apply"
    assert state(node) != before
    helper.invoke(object(), request_for(tuning, "restore"), services=services)
    after = state(node)
    if tuning.id == "fwupd_refresh":
        # fwupd itself is stopped and left to start on demand: its timer is back.
        assert after[0] == before[0] and after[2] == before[2]
    elif tuning.id == "watermark_boost":
        assert after[2] == "15000\n60\n" and after[:2] == before[:2]
    else:
        assert after == before


def test_the_simulated_helper_refuses_what_the_real_one_refuses(tmp_path):
    node, services, _ = sim(tmp_path)
    plain, consequential = helper_pb2.SetTuning, helper_pb2.SetConsequentialTuning
    refused = [
        plain(id="desktop", direction="apply"),
        plain(id="snapd", direction="restore"),
        consequential(id="bluetooth", direction="apply"),
        plain(id="avahi", direction="apply"),
        consequential(id="avahi", direction="apply"),
        plain(id="splash", direction="apply"),
        consequential(id="splash", direction="apply"),
        plain(id="bluetooth", direction="toggle"),
        plain(id="bluetooth", direction=""),
    ]
    for request in refused:
        with pytest.raises(helper.HelperRefused) as raised:
            helper.invoke(object(), request, services=services)
        assert raised.value.kind == "INVALID_ARGUMENT", request


# ── The doctor ──────────────────────────────────────────────────────────────


async def enrolled(agent_server, agent_fleet, agent_bundle, tmp_path, fleet):
    node = make_node(tmp_path, profile=profiles.SPARK_WITH_HELPER)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    fleet.node = node
    return node, report.node_id


@pytest.mark.asyncio
async def test_a_plain_tuning_is_changed_by_the_helper_with_no_login_and_re_read(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    opened = sabotage_ssh(monkeypatch)
    mark = len(node.commands)

    treated = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["bluetooth", "watermark_boost"],
        auth_enabled=False,
    )

    repairs = {r.check: r for r in treated.repairs if r.check.startswith("tuning-")}
    bluetooth = repairs["tuning-bluetooth"]
    assert bluetooth.via == "helper" and bluetooth.applied, bluetooth.detail
    assert "SetTuning" in bluetooth.action
    assert repairs["tuning-watermark-boost"].applied
    assert not node.system_units["bluetooth.service"].active
    assert node.system_units["cups.service"].active
    # Re-verified through Diagnose, and only the two named moved.
    assert treated.get("tuning-bluetooth").tuning["applied"] is True
    assert treated.get("tuning-watermark-boost").tuning["applied"] is True
    assert treated.get("tuning-printing").tuning["applied"] is False
    assert mutations(node, mark) == [] and opened == []
    assert ("ACTIONS", "set_tuning") in helper_fleet.service.helper_calls

    restored = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        restore=["bluetooth", "watermark_boost"],
        auth_enabled=False,
    )
    assert all(
        r.applied for r in restored.repairs if r.check.startswith("tuning-")
    ), restored.repairs
    assert node.system_units["bluetooth.service"].active
    assert restored.get("tuning-bluetooth").tuning["applied"] is False


@pytest.mark.asyncio
async def test_a_finding_the_helper_can_change_is_fixable_with_no_login(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    _, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    found = await doctor.diagnose(
        agent_server, node_id, tunings=ALL, auth_enabled=False
    )
    plain = found.get("tuning-bluetooth")
    assert plain.verdict == FIXABLE and plain.tuning["can_treat"] is True
    # The consequential class waits for sign-in; with none and no login it is a line.
    desktop = found.get("tuning-desktop")
    assert desktop.verdict == NEEDS_HUMAN and desktop.tuning["can_treat"] is False
    assert found.get("tuning-splash").verdict == NEEDS_HUMAN
    signed_in = await doctor.diagnose(
        agent_server, node_id, tunings=ALL, auth_enabled=True
    )
    assert signed_in.get("tuning-desktop").verdict == FIXABLE
    assert signed_in.get("tuning-desktop").tuning["can_treat"] is True
    # Advisory: no treat, ever.
    splash = signed_in.get("tuning-splash")
    assert splash.verdict == NEEDS_HUMAN
    assert splash.tuning["can_treat"] is False


@pytest.mark.asyncio
async def test_the_consequential_class_rides_the_helper_only_while_sign_in_is_on(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    sabotage_ssh(monkeypatch)

    off = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["desktop", "snapd"],
        auth_enabled=False,
    )
    for check in ("tuning-desktop", "tuning-snapd"):
        repair = next(r for r in off.repairs if r.check == check)
        assert not repair.applied and repair.via != "helper", repair.detail
        assert "run these on that machine" in repair.detail
    assert node.default_target == "graphical.target"
    assert node.system_units["gdm3.service"].active
    assert not any(
        call[1] == "set_consequential_tuning"
        for call in helper_fleet.service.helper_calls
    )

    on = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["desktop", "snapd"],
        auth_enabled=True,
    )
    for check in ("tuning-desktop", "tuning-snapd"):
        repair = next(r for r in on.repairs if r.check == check)
        assert repair.applied and repair.via == "helper", repair.detail
        assert "SetConsequentialTuning" in repair.action
    assert node.default_target == "multi-user.target"
    assert not node.system_units["gdm3.service"].active
    assert on.get("tuning-desktop").tuning["applied"] is True

    undone = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        restore=["desktop", "snapd"],
        auth_enabled=True,
    )
    assert node.default_target == "graphical.target"
    assert node.system_units["gdm3.service"].active
    assert undone.get("tuning-desktop").tuning["applied"] is False


@pytest.mark.asyncio
async def test_with_sign_in_off_a_consequential_tuning_keeps_its_ssh_path(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        tunings=ALL,
        apply=["desktop", "bluetooth"],
        auth_enabled=False,
    )
    by_check = {r.check: r for r in treated.repairs}
    # The plain one rides the helper; the consequential one, the login it had.
    assert by_check["tuning-bluetooth"].via == "helper"
    desktop = by_check["tuning-desktop"]
    assert desktop.applied and desktop.via != "helper", desktop.detail
    assert node.default_target == "multi-user.target"
    assert any("set-default" in e["command"] for e in node.commands)


@pytest.mark.asyncio
async def test_a_node_without_a_helper_changes_a_tuning_over_ssh_as_it_always_did(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path, profile=profiles.SPARK)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert repair.applied and repair.via != "helper", repair.detail
    assert not node.system_units["bluetooth.service"].active


@pytest.mark.asyncio
async def test_a_helper_that_cannot_do_it_leaves_the_ssh_path(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )

    async def unavailable(self, unit, request, timeout=None):
        raise helper.HelperUnavailable("ACTIONS", "STOPPED", "nothing is listening")

    monkeypatch.setattr(NodeOperations, "invoke_helper", unavailable)
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert repair.applied and repair.via != "helper", repair.detail
    assert not node.system_units["bluetooth.service"].active


def failing_helper(monkeypatch, kind, detail):
    async def failing(self, unit, request, timeout=None):
        raise helper.HelperRefused(kind, detail)

    monkeypatch.setattr(NodeOperations, "invoke_helper", failing)


@pytest.mark.asyncio
async def test_a_helper_failure_with_no_login_is_the_lines_to_run_not_an_error(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    failing_helper(monkeypatch, "FAILED", "systemctl failed: boom")
    opened = sabotage_ssh(monkeypatch)

    treated = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )

    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert not repair.applied and repair.via == "human", repair
    assert "sudo systemctl disable --now bluetooth.service" in repair.detail
    assert "error" not in repair.detail.lower()
    assert node.system_units["bluetooth.service"].active and opened == []


@pytest.mark.asyncio
async def test_a_partial_helper_change_is_reported_and_never_run_again_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    failing_helper(
        monkeypatch,
        "FAILED",
        "partial: systemctl disable --now cups.path: boom; ran: [systemctl "
        "disable --now cups.socket]; undone: []",
    )
    mark = len(node.commands)
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        tunings=ALL,
        apply=["printing"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-printing")
    assert not repair.applied and repair.via == "helper"
    assert "half-changed" in repair.detail and "cups.socket" in repair.detail
    # Only the drop-in file is put back: unit state already changed is not.
    assert "not rolled back" in repair.detail
    assert not any("cups" in c["command"] for c in node.commands[mark:])


@pytest.mark.asyncio
async def test_a_reply_where_no_step_ran_falls_back_to_ssh_and_is_not_applied(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    _, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )

    async def nothing_ran(self, unit, request, timeout=None):
        from spark_pulse.agent import agent_pb2

        asked = helper_pb2.HelperRequest.FromString(request).set_tuning
        reply = helper_pb2.HelperReply(
            tuning_set=helper_pb2.TuningSet(
                id=asked.id, direction=asked.direction, steps_run=0, steps_skipped=2
            )
        )
        return agent_pb2.HelperAnswer(reply=reply.SerializeToString())

    monkeypatch.setattr(NodeOperations, "invoke_helper", nothing_ran)
    treated = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )
    # Nothing was applied by the helper, so the SSH path had its turn; with no
    # login it is a line for a person, never a success.
    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert not repair.applied and repair.via == "human", repair
    assert "needs an SSH login" in repair.detail
    assert not any(
        r.check == "tuning-bluetooth" and r.via == "helper" for r in treated.repairs
    )


@pytest.mark.asyncio
async def test_the_plan_says_a_helper_clean_up_can_fall_back_to_a_login(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    _, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    without = await doctor.diagnose(
        agent_server, node_id, tunings=ALL, auth_enabled=False
    )
    plan = {p["check"]: p for p in without.repairs_plan}
    assert plan["tuning-bluetooth"]["transport"] == "helper"
    assert plan["tuning-bluetooth"]["fallback"] == "human"
    assert "tuning-desktop" not in plan  # consequential, sign-in off
    with_login = await doctor.diagnose(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        tunings=ALL,
        auth_enabled=True,
    )
    plan = {p["check"]: p for p in with_login.repairs_plan}
    assert plan["tuning-desktop"]["disruptive"] is True
    assert plan["tuning-bluetooth"]["fallback"] == "ssh"
    assert plan["tuning-bluetooth"]["fallback_needs_password"] is True


@pytest.mark.asyncio
async def test_a_first_step_that_changed_nothing_still_falls_back_to_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    """The helper's tee could not write: nothing ran, so the detail is not
    ``partial:`` and the login does the whole change."""
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    failing_helper(
        monkeypatch,
        "FAILED",
        "tee /etc/sysctl.d/90-watermark-boost.conf: cannot write: denied",
    )
    treated = await treat(
        agent_server,
        node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        tunings=ALL,
        apply=["watermark_boost"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-watermark-boost")
    assert repair.applied and repair.via != "helper", repair.detail
    assert treated.get("tuning-watermark-boost").tuning["applied"] is True


@pytest.mark.asyncio
async def test_a_skipped_reply_for_a_target_the_node_lacks_is_applied_after_a_reread(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    _, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )

    async def nothing_ran(self, unit, request, timeout=None):
        from spark_pulse.agent import agent_pb2

        asked = helper_pb2.HelperRequest.FromString(request).set_tuning
        reply = helper_pb2.HelperReply(
            tuning_set=helper_pb2.TuningSet(
                id=asked.id, direction=asked.direction, steps_run=0, steps_skipped=2
            )
        )
        return agent_pb2.HelperAnswer(reply=reply.SerializeToString())

    monkeypatch.setattr(NodeOperations, "invoke_helper", nothing_ran)

    real = doctor._diagnose
    calls = []

    async def second_read_passes(server, nid, **kwargs):
        calls.append(kwargs.get("tunings"))
        report, env = await real(server, nid, **kwargs)
        if len(calls) > 1:
            found = report.get("tuning-bluetooth")
            if found is not None:
                report.findings[report.findings.index(found)] = dataclasses.replace(
                    found, status="ok"
                )
        return report, env

    monkeypatch.setattr(doctor, "_diagnose", second_read_passes)
    treated = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert repair.applied and repair.via == "helper", repair
    assert "not on the node" in repair.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("breakage", ["unknown", "no_tuning"])
async def test_a_reread_that_is_not_a_real_reading_does_not_count_as_done(
    agent_server,
    agent_fleet,
    agent_bundle,
    tmp_path,
    helper_fleet,
    monkeypatch,
    breakage,
):
    _, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )

    async def nothing_ran(self, unit, request, timeout=None):
        from spark_pulse.agent import agent_pb2

        asked = helper_pb2.HelperRequest.FromString(request).set_tuning
        reply = helper_pb2.HelperReply(
            tuning_set=helper_pb2.TuningSet(
                id=asked.id, direction=asked.direction, steps_run=0, steps_skipped=2
            )
        )
        return agent_pb2.HelperAnswer(reply=reply.SerializeToString())

    monkeypatch.setattr(NodeOperations, "invoke_helper", nothing_ran)
    real = doctor._diagnose
    calls = []

    async def broken_reread(server, nid, **kwargs):
        calls.append(1)
        report, env = await real(server, nid, **kwargs)
        if len(calls) > 1:
            found = report.get("tuning-bluetooth")
            if found is not None:
                change = (
                    {"status": "unknown"} if breakage == "unknown" else {"tuning": None}
                )
                report.findings[report.findings.index(found)] = dataclasses.replace(
                    found, **change
                )
        return report, env

    monkeypatch.setattr(doctor, "_diagnose", broken_reread)
    treated = await treat(
        agent_server,
        node_id,
        access=None,
        tunings=ALL,
        apply=["bluetooth"],
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-bluetooth")
    assert not repair.applied, repair
