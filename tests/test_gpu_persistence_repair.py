"""GPU persistence mode as a helper repair (#406).

The row against the helper's declaration, the simulated handler (the one table
of #249), and the doctor repairing the ``gpu-persistence`` finding helper first
with the SSH and printed-line fallbacks, re-verified by ``Diagnose``. A GPU that
does not report persistence mode (a GB10's ``[N/A]``) is never offered one.
"""

from __future__ import annotations

import time

import pytest

from types import SimpleNamespace

from spark_pulse.agent import doctor, doctor_repairs, helper_pb2
from spark_pulse.agent.bootstrap_transport import RunResult
from spark_pulse.agent.doctor import FIXABLE, treat
from spark_pulse.agent.doctor_checks.gpu import PERSISTENCE_DISABLED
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
    assert row.answers(Finding(CHECK, "warn", "disabled", reading=PERSISTENCE_DISABLED))
    # Not any warning, and not a sentence: the typed marker alone.
    assert not row.answers(Finding(CHECK, "warn", "persistence mode is disabled"))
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
    assert "read persistence mode back as enabled" in repair.detail
    assert "until the next boot" in repair.detail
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
    assert "left persistence mode off" not in repair.detail
    assert node.system_units[UNIT].enabled
    assert treated.get(CHECK).status == "ok"


@pytest.mark.asyncio
async def test_a_daemon_that_leaves_the_mode_off_is_not_reported_as_a_lasting_fix(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, node_id = await enrolled(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_persistence(False).with_persistence_daemon_off()
    node.system_units[UNIT] = SystemUnit(UNIT, enabled=False, active=False)
    treated = await treat(agent_server, node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == CHECK)
    # The flag was run as well, and the report says the daemon did not set it.
    assert repair.applied, repair.detail
    assert "left persistence mode off" in repair.detail
    assert "survives a reboot" not in repair.detail
    assert node.signals.persistence is True
    assert treated.get(CHECK).status == "ok"


def test_the_simulated_helper_reports_what_it_observed_after_the_unit(tmp_path):
    node, services = sim(tmp_path)
    node.with_persistence(False).with_persistence_daemon_off()
    node.system_units[UNIT] = SystemUnit(UNIT, enabled=False, active=False)
    done = helper.invoke(object(), helper_pb2.SetGpuPersistence(), services=services)
    assert done.method == "nvidia-persistenced"
    assert done.flag_run and done.observed == "enabled"
    assert (
        doctor._persistence_outcome(
            SimpleNamespace(
                method="nvidia-persistenced", observed="disabled", flag_run=True
            )
        )[0]
        is False
    )
    assert (
        doctor._persistence_outcome(
            SimpleNamespace(method="nvidia-smi", observed="not_reported", flag_run=True)
        )[0]
        is False
    )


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


# ── The SSH step makes the helper's choice ──────────────────────────────────


class FakeStep:
    """Just enough of an SSH step: commands answered from a table, every
    privileged command recorded."""

    def __init__(self, answers):
        self.answers = answers
        self.ran = []
        self.session = SimpleNamespace(run=self.run_unprivileged)
        self.runner = SimpleNamespace(run=self.run_privileged)

    async def run_unprivileged(self, command, timeout=None):
        for prefix, result in self.answers.items():
            if command.startswith(prefix):
                return result() if callable(result) else result
        return RunResult(0, "", "")

    async def run_privileged(self, command, why=""):
        self.ran.append(command)
        return await self.run_unprivileged(command)


def disabled_finding():
    from spark_pulse.agent.doctor_checks.model import Finding

    return Finding(CHECK, "warn", "off", reading=PERSISTENCE_DISABLED)


@pytest.mark.asyncio
async def test_ssh_without_systemctl_runs_the_flag(monkeypatch):
    step = FakeStep(
        {
            "systemctl show": RunResult(127, "", "systemctl: command not found"),
            "nvidia-smi --query": RunResult(0, "Enabled\n", ""),
        }
    )
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert repair.applied and step.ran == ["nvidia-smi -pm 1"]


@pytest.mark.asyncio
async def test_ssh_enables_the_unit_only_when_it_is_loaded():
    step = FakeStep(
        {
            "systemctl show": RunResult(0, "LoadState=not-found\n", ""),
            "nvidia-smi --query": RunResult(0, "Enabled\n", ""),
        }
    )
    await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert step.ran == ["nvidia-smi -pm 1"]


@pytest.mark.asyncio
async def test_ssh_reports_a_masked_unit_and_runs_nothing():
    step = FakeStep({"systemctl show": RunResult(0, "LoadState=masked\n", "")})
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert not repair.applied and "masked" in repair.detail
    assert step.ran == []


@pytest.mark.asyncio
async def test_ssh_runs_the_flag_too_when_the_daemon_leaves_the_mode_off(monkeypatch):
    monkeypatch.setattr(doctor, "PERSISTENCE_SETTLE_SECONDS", 0.0)
    modes = ["Disabled\n", "Enabled\n"]
    step = FakeStep(
        {
            "systemctl show": RunResult(0, "LoadState=loaded\n", ""),
            "nvidia-smi --query": lambda: RunResult(0, modes[0], ""),
        }
    )

    async def run_privileged(command, why=""):
        step.ran.append(command)
        if command == "nvidia-smi -pm 1":
            modes[0] = modes[1]
        return RunResult(0, "", "")

    step.runner = SimpleNamespace(run=run_privileged)
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert step.ran == [
        "systemctl enable --now nvidia-persistenced.service",
        "nvidia-smi -pm 1",
    ]
    assert repair.applied and "was not on" in repair.detail


@pytest.mark.asyncio
async def test_ssh_falls_back_to_the_flag_when_the_manager_does_not_answer():
    step = FakeStep(
        {
            "systemctl show": RunResult(1, "", "Failed to connect to bus"),
            "nvidia-smi --query": RunResult(0, "Enabled\n", ""),
        }
    )
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert repair.applied and step.ran == ["nvidia-smi -pm 1"]
    assert "not known whether it survives a reboot" in repair.detail


@pytest.mark.asyncio
async def test_ssh_keeps_polling_through_a_failed_read_while_the_daemon_takes_over(
    monkeypatch,
):
    monkeypatch.setattr(doctor, "PERSISTENCE_SETTLE_SECONDS", 5.0)
    reads = [RunResult(0, "Enabled\n", ""), RunResult(1, "", "driver busy")]
    step = FakeStep(
        {
            "systemctl show": RunResult(0, "LoadState=loaded\n", ""),
            "nvidia-smi --query": lambda: reads.pop() if len(reads) > 1 else reads[0],
        }
    )
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    # One failed read is not an answer: the flag is not run for it.
    assert step.ran == ["systemctl enable --now nvidia-persistenced.service"]
    assert repair.applied and "reads back as enabled" in repair.detail


@pytest.mark.asyncio
async def test_ssh_settle_is_bounded_by_the_clock_not_by_sleeps(monkeypatch):
    monkeypatch.setattr(doctor, "PERSISTENCE_SETTLE_SECONDS", 0.3)
    step = FakeStep(
        {
            "systemctl show": RunResult(0, "LoadState=loaded\n", ""),
            "nvidia-smi --query": RunResult(1, "", "fails"),
        }
    )
    started = time.monotonic()
    repair = await doctor._ssh_enable_gpu_persistence(step, disabled_finding())
    assert time.monotonic() - started < 3
    # The window ended on unknown: the flag is tried once, and the read-back
    # after it (still unknown here) is the answer.
    assert not repair.applied and "reads back as unknown" in repair.detail
    assert step.ran == [
        "systemctl enable --now nvidia-persistenced.service",
        "nvidia-smi -pm 1",
    ]


def test_a_helper_reply_that_could_not_read_the_mode_back_says_what_was_done():
    reply = SimpleNamespace(
        method="nvidia-persistenced", observed="unknown", flag_run=False
    )
    ok, detail = doctor._persistence_outcome(reply)
    assert not ok
    assert "enabled the unit" in detail and "could not be read back" in detail
