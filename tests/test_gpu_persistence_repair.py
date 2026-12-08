"""GPU persistence mode as a helper repair (#406).

The row against the helper's declaration, the simulated handler (the one table
of #249), and the doctor repairing the ``gpu-persistence`` finding helper first
with the SSH and printed-line fallbacks, re-verified by ``Diagnose``. A GPU that
does not report persistence mode (a GB10's ``[N/A]``) is never offered one.
"""

from __future__ import annotations

import pytest

from spark_pulse.agent import doctor, doctor_repairs, helper_pb2
from spark_pulse.agent.doctor import FIXABLE, treat
from spark_pulse.agent.operations import NodeOperations
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.bootstrap_node import SystemUnit
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper
from tests.agent_bootstrap_fixtures import PASSWORD, make_node, password_prompt
from tests.test_agent_doctor import access, install, mutations
from tests import test_doctor_repairs as base
from tests.test_doctor_repairs import ADDRESS, declaration, sabotage_ssh

_clean = base._clean
helper_fleet = base.helper_fleet

CHECK = "gpu-persistence"
UNIT = "nvidia-persistenced.service"


def sim(tmp_path):
    node = make_node(tmp_path, profile=profiles.SPARK_WITH_HELPER)
    profiles.use(ADDRESS, profiles.SPARK_WITH_HELPER)
    helper_sim.bind_node(ADDRESS, node)
    service = MockDockerService()
    service.address = ADDRESS
    return node, (lambda _node: service)


async def enrolled(agent_server, agent_fleet, agent_bundle, tmp_path, fleet):
    node = make_node(tmp_path, profile=profiles.SPARK_WITH_HELPER)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    fleet.node = node
    return node, report.node_id


# ── The row and the simulated handler ───────────────────────────────────────


def test_the_row_matches_the_helpers_declaration():
    row = doctor_repairs.row_named("enable-gpu-persistence")
    decl = declaration("SetGpuPersistence")
    assert row.helper_action == "SetGpuPersistence" and row.helper_args == ()
    assert decl.unit == "ACTIONS" and decl.capabilities == ()
    assert row.disruptive is decl.disruptive is False
    assert decl.write_paths == ("/etc/systemd/system",)
    assert row.transports == (
        doctor_repairs.HELPER,
        doctor_repairs.SSH,
        doctor_repairs.HUMAN,
    )


def test_only_a_disabled_reading_is_answered_by_the_row():
    from spark_pulse.agent.doctor_checks.model import Finding

    row = doctor_repairs.row_named("enable-gpu-persistence")
    assert row.answers(Finding(CHECK, "warn", "disabled"))
    assert not row.answers(Finding(CHECK, "unknown", "N/A"))
    assert not row.answers(Finding(CHECK, "ok", "enabled"))


def test_the_simulated_helper_prefers_the_unit_and_falls_back_to_the_flag(tmp_path):
    node, services = sim(tmp_path)
    node.with_persistence(False)
    done = helper.invoke(object(), helper_pb2.SetGpuPersistence(), services=services)
    assert done.method == "nvidia-smi" and node.signals.persistence is True

    node.with_persistence(False)
    node.system_units[UNIT] = SystemUnit(UNIT, enabled=False, active=False)
    done = helper.invoke(object(), helper_pb2.SetGpuPersistence(), services=services)
    assert done.method == "nvidia-persistenced"
    assert node.system_units[UNIT].enabled and node.system_units[UNIT].active
    assert node.signals.persistence is True


def test_a_gpu_that_does_not_report_persistence_refuses_the_flag(tmp_path):
    node, services = sim(tmp_path)
    node.with_persistence_not_reported()
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(object(), helper_pb2.SetGpuPersistence(), services=services)
    assert raised.value.kind == "FAILED"
    assert node.signals.persistence is None


# ── The doctor ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_disabled_mode_is_repaired_by_the_helper_with_no_login_and_re_read(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_persistence(False)
    found = await doctor.diagnose(agent_server, node_id)
    assert found.get(CHECK).status == "warn"
    assert found.get(CHECK).verdict == FIXABLE
    plan = {p["check"]: p for p in found.repairs_plan}[CHECK]
    assert plan["transport"] == doctor_repairs.HELPER and not plan["needs_ssh"]
    assert plan["disruptive"] is False

    opened = sabotage_ssh(monkeypatch)
    mark = len(node.commands)
    treated = await treat(agent_server, node_id, access=None)

    repair = next(r for r in treated.repairs if r.check == CHECK)
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "SetGpuPersistence" in repair.action
    assert "nvidia-smi -pm 1" in repair.detail
    assert treated.get(CHECK).status == "ok"
    assert mutations(node, mark) == [] and opened == []
    assert ("ACTIONS", "set_gpu_persistence") in helper_fleet.service.helper_calls


@pytest.mark.asyncio
async def test_a_node_with_the_unit_gets_it_enabled_so_it_survives_a_reboot(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_persistence(False)
    node.system_units[UNIT] = SystemUnit(UNIT, enabled=False, active=False)
    treated = await treat(agent_server, node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == CHECK)
    assert repair.applied and "survives a reboot" in repair.detail
    assert node.system_units[UNIT].enabled
    assert treated.get(CHECK).status == "ok"


@pytest.mark.asyncio
async def test_a_gpu_that_reports_na_is_offered_no_repair(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_persistence_not_reported()
    found = await doctor.diagnose(agent_server, node_id)
    finding = found.get(CHECK)
    assert finding.status == "unknown" and finding.verdict != FIXABLE
    assert CHECK not in {p["check"] for p in found.repairs_plan}

    treated = await treat(agent_server, node_id, access=None)
    assert not [r for r in treated.repairs if r.check == CHECK]
    assert ("ACTIONS", "set_gpu_persistence") not in helper_fleet.service.helper_calls
    assert treated.get(CHECK).status == "unknown"


@pytest.mark.asyncio
async def test_a_node_without_a_helper_is_repaired_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path, profile=profiles.SPARK)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_persistence(False)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == CHECK)
    assert repair.applied and repair.via == "ssh", repair.detail
    assert repair.action == "nvidia-smi -pm 1"
    assert node.signals.persistence is True
    assert treated.get(CHECK).status == "ok"


@pytest.mark.asyncio
async def test_over_ssh_a_node_with_the_unit_enables_it_not_the_flag(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path, profile=profiles.SPARK)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_persistence(False)
    node.system_units[UNIT] = SystemUnit(UNIT, enabled=False, active=False)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == CHECK)
    assert repair.applied, repair.detail
    assert repair.action == f"systemctl enable --now {UNIT}"
    assert node.system_units[UNIT].enabled
    assert treated.get(CHECK).status == "ok"


@pytest.mark.asyncio
async def test_a_helper_that_fails_with_no_login_is_a_line_to_run_not_an_error(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_persistence(False)

    async def failing(self, unit, request, timeout=None):
        raise helper.HelperRefused("FAILED", "nvidia-smi -pm 1 failed")

    monkeypatch.setattr(NodeOperations, "invoke_helper", failing)
    treated = await treat(agent_server, node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == CHECK)
    assert not repair.applied and repair.via == "human"
    assert "nvidia-persistenced" in repair.detail
    assert "nvidia-smi -pm 1" in repair.detail
    assert node.signals.persistence is False
