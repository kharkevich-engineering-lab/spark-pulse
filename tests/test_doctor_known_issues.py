# ruff: noqa: F811
"""Known kernel and driver problems (#267): the table, its schema, the matching,
the two checks that read it, and the decision that fixes the one it can.

The agent takes the reading (``kernel`` in ``diagnose.rs``) and the helper writes
the fix (``SetKernelCmdlineSnippet``); what is pinned here is the control
plane's half: how a row matches, how the readings are worded, and how a named
fix travels the helper, then SSH, then the printed lines.
"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from spark_pulse.agent.bootstrap_probe import SudoAuthFailed
from spark_pulse.agent import (
    doctor,
    doctor_repairs,
    helper_pb2,
    helper_registry,
    known_issues,
)
from spark_pulse.agent.doctor import NEEDS_DECISION, NEEDS_HUMAN, treat
from spark_pulse.agent.doctor_checks import CheckContext, Reads, evaluate_reads
from spark_pulse.agent.doctor_checks import kernel as kernel_checks
from spark_pulse.agent.doctor_repairs import HELPER, HUMAN, SSH
from spark_pulse.mock import helper_sim, node_signals, profiles
from spark_pulse.tools import helper
from tests.agent_bootstrap_fixtures import make_node
from tests.test_agent_doctor import access, install
from tests.test_doctor_repairs import (  # noqa: F401 - fixtures
    Passwords,
    _clean,
    env_for,
    helper_fleet,
    sabotage_ssh,
    sim_node,
)

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = ROOT / "spark_pulse" / "schemas" / "known_issues.schema.json"
SOURCE = (
    "https://forums.developer.nvidia.com/t/dgx-spark-regression-kernel-7-0-0-1019-"
    "nvidia-causes-nccl-roce-ibv-reg-mr-iova2-enomem-6-17-0-1032-works/383023"
)
BAD = "7.0.0-1019-nvidia"
GIB_KB = 1024 * 1024


# ── The table ───────────────────────────────────────────────────────────────


def test_the_bundled_table_validates_against_its_schema():
    schema = json.loads(SCHEMA.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(yaml.safe_load(known_issues.TABLE.read_text()), schema)
    assert [i.id for i in known_issues.load()] == [
        "kernel-7.0.0-1019-regroce-enomem",
        "cma-total-zero-kho-signature",
    ]


def test_every_row_cites_a_source_and_never_names_a_cause():
    for issue in known_issues.load():
        assert issue.source == SOURCE
        assert "known regression" in issue.remedy.lower()
        assert "does not name a cause" in issue.remedy
        # The wording stops at what the thread reports.
        for claim in ("caused by", "because of", "the cause is", "root cause"):
            assert claim not in issue.remedy.lower()


def test_the_table_is_shipped_with_the_package():
    text = (ROOT / "pyproject.toml").read_text()
    assert '"agent/known_issues.yaml"' in text
    assert '"schemas/*.json"' in text


@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda row: row.pop("source"), "no 'source'"),
        (lambda row: row.update(source="http://x"), "https URL"),
        (lambda row: row.update(severity="fatal"), "severity"),
        (lambda row: row.update(fix="reboot"), "fix"),
        (lambda row: row.update(signature="other"), "signature"),
        (lambda row: row["match"].update(kernel="("), "regex"),
        (lambda row: row["match"].update(arch="riscv"), "arch"),
        (lambda row: row["match"].update(driver={"min": "five"}), "range"),
    ],
)
def test_a_row_that_breaks_the_shape_is_refused_whole(mutate, fragment):
    data = yaml.safe_load(known_issues.TABLE.read_text())
    mutate(data["issues"][0])
    with pytest.raises(known_issues.KnownIssuesError, match=fragment):
        known_issues.parse(yaml.safe_dump(data))
    if fragment not in ("regex", "range"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(data, json.loads(SCHEMA.read_text()))


def test_a_table_with_two_rows_of_one_id_is_refused():
    data = yaml.safe_load(known_issues.TABLE.read_text())
    data["issues"].append(dict(data["issues"][0]))
    with pytest.raises(known_issues.KnownIssuesError, match="share an id"):
        known_issues.parse(yaml.safe_dump(data))


@pytest.mark.parametrize(
    "kernel,arch,hit",
    [
        # Affected.
        ("7.0.0-1019-nvidia", "aarch64", True),
        # Fixed: the releases the thread reports working, and the next build.
        ("6.17.0-1031-nvidia", "aarch64", False),
        ("6.17.0-1032-nvidia", "aarch64", False),
        ("7.0.0-1020-nvidia", "aarch64", False),
        ("7.0.0-10190-nvidia", "aarch64", False),
        # Another architecture.
        ("7.0.0-1019-nvidia", "x86_64", False),
        ("7.0.0-1019-nvidia", "", False),
        # Not the NVIDIA flavour.
        ("7.0.0-1019-generic", "aarch64", False),
        ("", "aarch64", False),
    ],
)
def test_the_kernel_row_matches_only_the_release_it_names(kernel, arch, hit):
    row = known_issues.load()[0]
    assert row.matches(kernel, arch) is hit
    assert (row in known_issues.matching(kernel, arch)) is hit


def test_a_driver_range_is_met_only_by_a_driver_that_was_read():
    row = known_issues.parse(
        yaml.safe_dump(
            {
                "version": 1,
                "issues": [
                    {
                        "id": "d",
                        "title": "t",
                        "match": {
                            "kernel": "nvidia$",
                            "driver": {"min": "580.0", "max": "580.95.05"},
                        },
                        "severity": "warn",
                        "source": "https://example.com/x",
                        "remedy": "r",
                    }
                ],
            }
        )
    )[0]
    assert row.matches("6.17.0-1-nvidia", "aarch64", "580.95.05")
    assert row.matches("6.17.0-1-nvidia", "aarch64", "580.1")
    assert not row.matches("6.17.0-1-nvidia", "aarch64", "580.95.06")
    assert not row.matches("6.17.0-1-nvidia", "aarch64", "575.51")
    # No reading is no match, never a pass.
    assert not row.matches("6.17.0-1-nvidia", "aarch64", "")
    assert not row.matches("6.17.0-1-nvidia", "aarch64", "N/A")


def test_the_signature_row_is_not_a_plain_kernel_match():
    assert known_issues.matching("6.17.0-1021-nvidia", "aarch64") == []
    row = known_issues.with_signature("cma-total-zero", "6.17.0-1021-nvidia", "aarch64")
    assert row is not None and row.fix == "kho-off"
    assert (
        known_issues.with_signature("cma-total-zero", "6.8.0-45-generic", "x86_64")
        is None
    )


def test_the_snippet_the_doctor_prints_is_the_text_the_helper_writes():
    rust = (ROOT / "helper" / "src" / "kernel.rs").read_text()
    for line in known_issues.SNIPPET_FILE_TEXT["kho-off"].splitlines():
        # The Rust constant spells a double quote as \" inside a string.
        assert line.replace('"', '\\"') in rust, line
    assert known_issues.SNIPPET_FILES["kho-off"].endswith("/99-zz-kho-off.cfg")
    assert "99-zz-kho-off.cfg" in rust
    assert known_issues.SNIPPET_FILES["kho-off"] == node_signals.KHO_SNIPPET_PATH
    agent = (ROOT / "agent" / "src" / "executor" / "checks" / "diagnose.rs").read_text()
    assert f'"{known_issues.SNIPPET_FILES["kho-off"]}"' in agent


# ── The two checks, from typed readings ─────────────────────────────────────


def reads(**values):
    base = {
        "release": BAD,
        "arch": "aarch64",
        "meminfo_read": True,
        "cmdline_read": True,
        "cmdline": ["BOOT_IMAGE=/vmlinuz", "ro", "quiet"],
        "kho_snippet_present": False,
        "kho_snippet": "",
        "cma_total_kb": 0,
        "cma_free_kb": 9 * GIB_KB,
        "uptime_seconds": 3 * 86400,
    }
    base.update(values)
    return Reads(values=base)


def judge(check_id, reads_):
    check = next(c for c in kernel_checks.KERNEL_CHECKS if c.id == check_id)
    return evaluate_reads(check, reads_, CheckContext(), channel="agent")


def test_a_kernel_with_a_known_regression_is_a_decision_that_cites_the_source():
    found = judge("kernel-known-issues", reads())
    assert found.status == "warn" and found.verdict == NEEDS_DECISION
    assert "known regression" in found.detail and SOURCE in found.detail
    assert found.category == "kernel" and found.tier == "light"
    assert kernel_checks.fix_of(found) == ("kernel_fix", "kho-off")
    assert "cause" in found.remedy  # it says the thread names none
    # A page that read a cause into it would be wrong: nothing here claims one.
    assert "caused" not in found.detail.lower()


def test_the_fixed_kernels_say_nothing_is_known():
    for release in ("6.17.0-1032-nvidia", "6.17.0-1031-nvidia"):
        found = judge("kernel-known-issues", reads(release=release))
        assert found.status == "ok" and found.reading == ""


def test_an_unread_release_is_unknown_never_ok():
    assert judge("kernel-known-issues", reads(release="")).status == "unknown"
    assert judge("cma-signature", reads(release="")).status == "unknown"
    gone = Reads(reachable=False, error="the agent did not answer")
    assert judge("cma-signature", gone).status == "unknown"


@pytest.mark.parametrize(
    "total,free,fires",
    [
        (0, 9 * GIB_KB, True),
        (0, GIB_KB, True),
        (0, GIB_KB - 1, False),
        (0, 0, False),
        (1_048_576, 9 * GIB_KB, False),
    ],
)
def test_the_signature_is_a_zero_pool_beside_a_gibibyte_or_more_free(
    total, free, fires
):
    found = judge("cma-signature", reads(cma_total_kb=total, cma_free_kb=free))
    assert (found.status == "warn") is fires
    if fires:
        assert found.verdict == NEEDS_DECISION and SOURCE in found.detail
        assert "known regression" in found.detail


def test_kho_off_or_a_cma_setting_on_the_command_line_is_ok():
    on = reads(
        cmdline=["ro", "kho=off"],
        kho_snippet_present=True,
        kho_snippet=known_issues.SNIPPET_FILE_TEXT["kho-off"],
    )
    found = judge("cma-signature", on)
    assert found.status == "ok" and "kho=off" in found.detail
    found = judge("cma-signature", reads(cmdline=["ro", "cma=512M"]))
    assert found.status == "ok" and "cma=512M" in found.detail
    # The kernel finding agrees: the setting is in effect.
    found = judge("kernel-known-issues", on)
    assert found.status == "ok"
    assert kernel_checks.fix_of(found) == ("kernel_fix_applied", "kho-off")


def test_a_written_drop_in_the_running_kernel_lacks_is_pending_a_reboot():
    pending = reads(
        kho_snippet_present=True,
        kho_snippet=known_issues.SNIPPET_FILE_TEXT["kho-off"],
    )
    for check in ("cma-signature", "kernel-known-issues"):
        found = judge(check, pending)
        assert found.status == "warn" and found.verdict == "nothing-to-do"
        assert "waits for a reboot" in found.detail
        assert "never reboots" in found.remedy
        assert kernel_checks.fix_of(found)[0] == "kernel_fix_pending"
    # After the reboot the word is on the command line: ok.
    rebooted = reads(
        kho_snippet_present=True,
        kho_snippet=known_issues.SNIPPET_FILE_TEXT["kho-off"],
        cmdline=["ro", "kho=off"],
    )
    assert judge("cma-signature", rebooted).status == "ok"


def test_off_aarch64_and_off_the_nvidia_kernels_the_signature_is_not_applicable():
    for values in (
        {"arch": "x86_64", "release": "6.8.0-45-generic", "cma_total_kb": 0},
        {"arch": "aarch64", "release": "6.8.0-45-generic"},
    ):
        found = judge("cma-signature", reads(**values))
        assert found.status == "ok" and "not applicable" in found.detail


def test_meminfo_that_cannot_be_read_is_unknown_and_a_missing_pool_is_not_a_zero():
    unread = reads(meminfo_read=False)
    assert judge("cma-signature", unread).status == "unknown"
    no_pool = Reads(
        values={
            "release": "6.17.0-1021-nvidia",
            "arch": "aarch64",
            "meminfo_read": True,
            "cmdline": [],
        }
    )
    found = judge("cma-signature", no_pool)
    assert found.status == "ok" and "no CMA pool" in found.detail


def test_a_long_uptime_adds_the_hint_to_a_finding_that_fires_and_to_nothing_else():
    long_up = reads(uptime_seconds=8 * 86400)
    for check in ("kernel-known-issues", "cma-signature"):
        assert kernel_checks.UPTIME_HINT.strip() in judge(check, long_up).detail
        assert kernel_checks.UPTIME_HINT.strip() not in judge(check, reads()).detail
    fixed = reads(release="6.17.0-1032-nvidia", uptime_seconds=30 * 86400)
    assert judge("kernel-known-issues", fixed).status == "ok"
    assert "reboot cleared" not in judge("kernel-known-issues", fixed).detail
    # Exactly seven days is not above seven.
    edge = reads(uptime_seconds=7 * 86400)
    assert "reboot cleared" not in judge("kernel-known-issues", edge).detail


# ── The repair row ──────────────────────────────────────────────────────────


def offered():
    return judge("cma-signature", reads())


def test_the_row_is_a_disruptive_reversible_helper_first_decision_that_needs_a_reboot():
    row = doctor_repairs.row_named("set-kernel-snippet")
    assert row.transports == (HELPER, SSH, HUMAN)
    assert row.helper_action == "SetKernelCmdlineSnippet"
    assert row.disruptive and row.needs_reboot and row.decision and row.ssh_privileged
    decl = next(
        a for a in helper_registry.actions() if a.name == "SetKernelCmdlineSnippet"
    )
    assert decl.disruptive and decl.unit == "ACTIONS"
    assert decl.write_paths == ("/etc/default/grub.d", "/boot/grub")
    built = row.build(doctor_repairs.RepairFacts(choice="kho-off", enabled=False))
    assert built == {"id": helper_pb2.KERNEL_SNIPPET_ID_KHO_OFF, "enabled": False}
    # Only a finding that still offers the fix is the row's.
    assert doctor_repairs.row_for(offered()) is row
    applied = judge(
        "cma-signature",
        reads(
            cmdline=["kho=off"],
            kho_snippet_present=True,
            kho_snippet=known_issues.SNIPPET_FILE_TEXT["kho-off"],
        ),
    )
    assert doctor_repairs.row_for(applied) is None


def test_with_sign_in_off_the_helper_is_never_the_transport():
    row = doctor_repairs.row_named("set-kernel-snippet")
    off = env_for(helper_up=True, agent_up=True, ssh=False, auth=False)
    assert doctor_repairs.select(row, off) == HUMAN
    with_login = env_for(helper_up=True, agent_up=True, ssh=True, auth=False)
    assert doctor_repairs.select(row, with_login) == SSH
    on = env_for(helper_up=True, agent_up=True, ssh=True, auth=True)
    assert doctor_repairs.select(row, on) == HELPER


def test_the_decision_stays_one_while_a_transport_can_carry_it_and_is_lines_otherwise():
    found = offered()
    helper_env = env_for(helper_up=True, agent_up=True, ssh=False, auth=True)
    assert doctor_repairs.settle(found, helper_env).verdict == NEEDS_DECISION
    plan = doctor_repairs.plan_entry(found, helper_env)
    assert plan["transport"] == HELPER and plan["needs_reboot"] and plan["disruptive"]
    bare = env_for(helper_up=False, agent_up=True, ssh=False, auth=True)
    human = doctor_repairs.settle(found, bare)
    assert human.verdict == NEEDS_HUMAN
    for part in ("tee /etc/default/grub.d/99-zz-kho-off.cfg", "update-grub", "reboot"):
        assert part in human.remedy
    assert "rm -f" not in human.remedy
    assert "kho=off" in human.remedy
    entry = doctor_repairs.plan_entry(human, bare)
    assert entry["transport"] == HUMAN and "update-grub" in entry["line"]


# ── Treat, over the simulated helper ────────────────────────────────────────


def regression_node(tmp_path):
    node = make_node(tmp_path)
    node.with_kernel(BAD).with_kho_cma_signature()
    return node


async def node_of(agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet):
    node = regression_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    return node, report


@pytest.mark.asyncio
async def test_the_simulated_node_on_the_bad_kernel_yields_both_findings_with_the_source(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    _, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=True)
    for check in ("kernel-known-issues", "cma-signature"):
        finding = found.get(check)
        assert finding.status == "warn" and finding.verdict == NEEDS_DECISION
        assert SOURCE in finding.detail
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["cma-signature"]["transport"] == HELPER
    assert plan["cma-signature"]["needs_reboot"] is True


@pytest.mark.asyncio
async def test_on_the_fixed_kernel_neither_fires_and_a_workstation_is_not_applicable(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    node.with_kernel("6.17.0-1032-nvidia")
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    found = await doctor.diagnose(agent_server, report.node_id)
    assert found.get("kernel-known-issues").status == "ok"
    assert found.get("cma-signature").status == "ok"
    assert not [p for p in found.repairs_plan if p["check"] in kernel_checks_ids()]

    station = make_node(tmp_path / "ws", profile=profiles.WORKSTATION, machine="x86_64")
    ws = await install(agent_server, agent_fleet, station, agent_bundle)
    found = await doctor.diagnose(agent_server, ws.node_id)
    assert "not applicable" in found.get("cma-signature").detail
    assert found.get("cma-signature").status == "ok"


def kernel_checks_ids():
    return {c.id for c in kernel_checks.KERNEL_CHECKS}


@pytest.mark.asyncio
async def test_a_fix_is_never_applied_unless_a_treat_names_it(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    treated = await treat(agent_server, report.node_id, access=None, auth_enabled=True)
    assert not node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []
    note = next(r for r in treated.repairs if r.check == "cma-signature")
    assert not note.applied and "not attempted" in note.detail


@pytest.mark.asyncio
async def test_applying_through_the_helper_then_rebooting_turns_the_finding_ok(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    opened = sabotage_ssh(monkeypatch)
    cmdline_before = node.path("/proc/cmdline", "root")
    node.with_cmdline("ro quiet")
    words_before = cmdline_before.read_text()

    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=True,
        fixes=["kho-off"],
    )
    repairs = [r for r in treated.repairs if r.applied]
    assert len(repairs) == 1, treated.repairs
    repair = repairs[0]
    assert repair.via == "helper" and "SetKernelCmdlineSnippet" in repair.action
    assert "kho-off" in repair.action and "never does" in repair.detail
    assert opened == []
    assert ("ACTIONS", "set_kernel_cmdline_snippet") in (
        helper_fleet.service.helper_calls
    )
    written = node.path(node_signals.KHO_SNIPPET_PATH, "root").read_text()
    assert written == known_issues.SNIPPET_FILE_TEXT["kho-off"]
    # It never reboots: the running command line is exactly as it was.
    assert cmdline_before.read_text() == words_before
    for check in ("kernel-known-issues", "cma-signature"):
        finding = treated.get(check)
        assert finding.status == "warn" and "waits for a reboot" in finding.detail
        assert kernel_checks.fix_of(finding)[0] == "kernel_fix_pending"
        assert finding.verdict == "nothing-to-do"

    # The reboot, simulated: the running kernel now carries the word.
    node.with_cmdline("kho=off")
    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=True)
    assert found.get("cma-signature").status == "ok"
    assert found.get("kernel-known-issues").status == "ok"
    assert kernel_checks.fix_of(found.get("cma-signature"))[0] == "kernel_fix_applied"


@pytest.mark.asyncio
async def test_removing_the_snippet_restores_the_finding(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    await treat(
        agent_server, report.node_id, access=None, auth_enabled=True, fixes=["kho-off"]
    )
    assert node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=True,
        unfixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.applied)
    assert repair.via == "helper" and "enabled=False" in repair.action
    assert not node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()
    # Nothing is pending any more; the regression is a decision again.
    assert treated.get("cma-signature").verdict == NEEDS_DECISION
    assert kernel_checks.fix_of(treated.get("cma-signature"))[0] == "kernel_fix"


@pytest.mark.asyncio
async def test_a_fix_that_nothing_offers_is_reported_not_done(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    treated = await treat(
        agent_server, report.node_id, access=None, auth_enabled=True, fixes=["kho-off"]
    )
    note = next(r for r in treated.repairs if "kho-off" in r.detail)
    assert not note.applied and "not offered" in note.detail
    assert not node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()


@pytest.mark.asyncio
async def test_with_sign_in_off_the_helper_is_not_used_for_the_snippet(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    # No login either: the exact lines, and nothing is run.
    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=False)
    assert found.get("cma-signature").verdict == NEEDS_HUMAN
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=False,
        fixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    assert repair.via == "human" and not repair.applied
    assert "update-grub" in repair.detail and "tee" in repair.detail
    assert not node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_with_sign_in_off_and_a_login_the_snippet_goes_over_ssh_with_sudo(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    passwords = Passwords()
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
        auth_enabled=False,
        fixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    assert repair.via == "ssh", repair.detail
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []
    assert passwords.asked == 1
    assert repair.applied, repair.detail
    written = node.path(node_signals.KHO_SNIPPET_PATH, "root").read_text()
    assert written == known_issues.SNIPPET_FILE_TEXT["kho-off"]
    assert "update-grub" in repair.action and "never does" in repair.detail


@pytest.mark.asyncio
async def test_a_failing_update_grub_over_ssh_puts_the_drop_in_back(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_update_grub_failing("grub-mkconfig: no space left")
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=Passwords(),
        auth_enabled=False,
        fixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    assert repair.via == "ssh" and not repair.applied
    assert "no space left" in repair.detail and "put back as it was" in repair.detail
    assert not node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()


@pytest.mark.asyncio
async def test_a_helper_that_refuses_is_final_and_a_failure_falls_to_the_next_transport(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "SetKernelCmdlineSnippet",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.FAILED, detail="partial: boom; ran: [wrote]"
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=Passwords(),
        auth_enabled=True,
        fixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    # A half-made change is reported and never repeated over SSH.
    assert repair.via == "helper" and not repair.applied
    assert "not retried over SSH" in repair.detail


def test_the_simulated_helper_writes_and_removes_the_drop_in_and_never_touches_the_cmdline(
    tmp_path,
):
    node, services, _ = sim_node(tmp_path)
    cmdline = node.path("/proc/cmdline", "root")
    node.with_cmdline("ro")
    before = cmdline.read_text()
    on = helper.invoke(
        object(),
        helper_pb2.SetKernelCmdlineSnippet(
            id=helper_pb2.KERNEL_SNIPPET_ID_KHO_OFF, enabled=True
        ),
        services=services,
    )
    assert on.enabled and on.changed
    assert node.path(on.path, "root").read_text().endswith('kho=off"\n')
    again = helper.invoke(
        object(),
        helper_pb2.SetKernelCmdlineSnippet(
            id=helper_pb2.KERNEL_SNIPPET_ID_KHO_OFF, enabled=True
        ),
        services=services,
    )
    assert not again.changed
    off = helper.invoke(
        object(),
        helper_pb2.SetKernelCmdlineSnippet(
            id=helper_pb2.KERNEL_SNIPPET_ID_KHO_OFF, enabled=False
        ),
        services=services,
    )
    assert off.changed and not node.path(on.path, "root").exists()
    assert cmdline.read_text() == before
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(
            object(),
            helper_pb2.SetKernelCmdlineSnippet(id=0, enabled=True),
            services=services,
        )
    assert raised.value.kind == "INVALID_ARGUMENT"


def test_a_treat_is_told_which_fixes_by_the_router():
    # The router splits fixes from tunings and refuses an id it does not know.
    from spark_pulse.routers import nodes

    assert nodes._tuning_ids(
        {"apply": ["kho-off", "helper"]}, "apply", extra=("helper", "kho-off")
    ) == ["kho-off", "helper"]
    with pytest.raises(Exception) as raised:
        nodes._tuning_ids({"apply": ["kho-off"]}, "apply")
    assert "Unknown node clean-up" in str(raised.value.detail)


# ── What a person is told to type ───────────────────────────────────────────


def _parses(command: str) -> bool:
    import subprocess

    return (
        subprocess.run(
            ["bash", "-n"], input=command, text=True, capture_output=True
        ).returncode
        == 0
    )


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("control_node", [True, False])
def test_the_printed_lines_paste_and_never_chain_a_reboot(enabled, control_node):
    text = kernel_checks.human_lines("kho-off", enabled, control_node)
    commands = kernel_checks.commands_in(text)
    assert commands[-1] == "sudo reboot" and "sudo update-grub" in commands
    path = known_issues.SNIPPET_FILES["kho-off"]
    for command in commands:
        assert _parses(command), command
        # No parentheses outside the quoted line, no chain, no comment.
        assert "&&" not in command and ";" not in command
        assert "(" not in command.replace(known_issues.SNIPPET_LINES["kho-off"], "")
        assert ("reboot" in command) == (command == "sudo reboot")
    if enabled:
        assert any(c.startswith("echo '") and f"sudo tee {path}" in c for c in commands)
        assert not any(" rm " in c for c in commands)
    else:
        assert f"sudo rm -f {path}" in commands
        assert not any("tee" in c for c in commands)
    # The reboot is a warned, separate step, and on the control node it says
    # the control plane goes down with it.
    assert "separate step" in text and "interrupts" in text
    assert ("takes the control plane down" in text) == control_node


def test_a_restore_no_transport_can_carry_prints_the_removal_not_the_apply():
    row = doctor_repairs.row_named("set-kernel-snippet")
    pending = judge(
        "cma-signature",
        reads(
            kho_snippet_present=True,
            kho_snippet=known_issues.SNIPPET_FILE_TEXT["kho-off"],
        ),
    )
    line = row.human_line(pending, enabled=False, control_node=True)
    assert "sudo rm -f /etc/default/grub.d/99-zz-kho-off.cfg" in line
    assert "tee" not in line and "takes the control plane down" in line
    assert "tee" in row.human_line(offered(), enabled=True)
    # The default stays the apply, and the control node's warning is the plan's.
    from dataclasses import replace

    bare = replace(
        env_for(helper_up=False, agent_up=True, ssh=False, auth=True),
        control_node=True,
    )
    entry = doctor_repairs.plan_entry(doctor_repairs.settle(offered(), bare), bare)
    assert "takes the control plane down" in entry["line"]


@pytest.mark.asyncio
async def test_a_restore_with_no_transport_says_how_to_remove_it(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    node.with_kho_snippet()
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=False,
        unfixes=["kho-off"],
    )
    note = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    assert note.via == "human" and not note.applied
    assert "rm -f /etc/default/grub.d/99-zz-kho-off.cfg" in note.detail
    assert "tee" not in note.detail
    assert node.path(node_signals.KHO_SNIPPET_PATH, "root").exists()


# ── A kho=off nobody here wrote ─────────────────────────────────────────────


def test_kho_off_set_by_hand_is_ok_and_leaves_nothing_to_remove():
    by_hand = reads(cmdline=["ro", "kho=off"])
    for check in ("cma-signature", "kernel-known-issues"):
        found = judge(check, by_hand)
        assert found.status == "ok"
        assert "outside Spark Pulse" in found.detail
        assert kernel_checks.fix_of(found) == ("", "")
        assert doctor_repairs.row_for(found) is None
    # A drop-in of ours that does not carry the word is not the setting either.
    stray = reads(
        cmdline=["ro", "kho=off"], kho_snippet_present=True, kho_snippet="# empty\n"
    )
    assert kernel_checks.fix_of(judge("cma-signature", stray)) == ("", "")


# ── Every row that matches ──────────────────────────────────────────────────


def test_every_matching_row_is_reported_and_the_worst_leads(monkeypatch):
    from dataclasses import replace

    first = known_issues.matching(BAD, "aarch64")[0]
    mild = replace(first, id="mild", title="A mild one", fix="", severity="warn")
    bad = replace(first, id="bad", title="A bad one", fix="", severity="broken")
    monkeypatch.setattr(known_issues, "matching", lambda r, a: [mild, bad, first])
    found = judge("kernel-known-issues", reads())
    assert found.status == "broken" and "A bad one" in found.detail
    assert "Also matching" in found.detail and "A mild one" in found.detail
    assert first.title in found.detail
    # With nothing worse, the row that offers the fix leads and carries it.
    monkeypatch.setattr(known_issues, "matching", lambda r, a: [mild, first])
    found = judge("kernel-known-issues", reads())
    assert kernel_checks.fix_of(found) == ("kernel_fix", "kho-off")
    assert "A mild one" in found.detail


# ── The SSH step's undo ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_failing_update_grub_over_ssh_restores_a_drop_in_that_was_there(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    prior = "# somebody's own drop-in\nGRUB_TIMEOUT=3\n"
    path = node.path(node_signals.KHO_SNIPPET_PATH, "root")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(prior)
    node.with_update_grub_failing("grub-mkconfig: no space left")
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=Passwords(),
        auth_enabled=False,
        fixes=["kho-off"],
    )
    repair = next(r for r in treated.repairs if r.check in kernel_checks_ids())
    assert not repair.applied and "put back as it was" in repair.detail
    assert path.read_text() == prior


class _Result:
    def __init__(self, ok=True, stdout="", stderr="", returncode=None):
        self.ok = ok
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = (0 if ok else 1) if returncode is None else returncode


class _FakeSession:
    def __init__(self, exists, content=""):
        self.exists, self.content = exists, content

    async def run(self, command, timeout=0):
        if command.startswith("test -e"):
            return _Result(ok=self.exists)
        return _Result(stdout=self.content)


class _FakeRunner:
    """Succeeds at the write, fails ``update-grub``, and answers the undo with
    whatever it is given."""

    def __init__(self, undo):
        self.undo, self.ran = undo, []

    async def run(self, command, *, why, timeout=60.0, stdin=None):
        self.ran.append(command)
        if command == "update-grub":
            return _Result(ok=False, stderr="no space left")
        if "put the GRUB drop-in back" in why:
            if isinstance(self.undo, Exception):
                raise self.undo
            return self.undo
        return _Result()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "undo",
    [
        doctor.SudoDeclined("restore it", "no password was given"),
        SudoAuthFailed("the password was refused"),
        _Result(ok=False, stderr="read-only file system"),
    ],
)
async def test_an_undo_that_cannot_run_is_a_partial_failure_naming_what_ran(undo):
    runner = _FakeRunner(undo)
    step = doctor._SshStep(
        server=None, session=_FakeSession(False), runner=runner, caps=None, paths=None
    )
    finding = offered()
    repair = await doctor._ssh_set_kernel_snippet(step, finding, "kho-off", True)
    assert not repair.applied
    assert repair.detail.startswith("partial: update-grub failed: no space left")
    assert "back failed" in repair.detail and "ran: [wrote " in repair.detail


@pytest.mark.asyncio
async def test_a_removal_whose_update_grub_fails_puts_the_file_back_exactly():
    runner = _FakeRunner(_Result())
    step = doctor._SshStep(
        server=None,
        session=_FakeSession(True, known_issues.SNIPPET_FILE_TEXT["kho-off"]),
        runner=runner,
        caps=None,
        paths=None,
    )
    repair = await doctor._ssh_set_kernel_snippet(step, offered(), "kho-off", False)
    assert not repair.applied and "put back as it was" in repair.detail
    assert runner.ran[0].startswith("rm -f ") and runner.ran[-1].startswith("tee ")


# ── No finding offers it: nothing is opened ─────────────────────────────────


@pytest.mark.asyncio
async def test_a_fix_nothing_offers_opens_no_session_and_asks_for_no_password(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    passwords = Passwords()
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
        auth_enabled=False,
        fixes=["kho-off"],
        unfixes=["kho-off"],
    )
    notes = [r for r in treated.repairs if "kho-off" in r.detail]
    assert len(notes) == 2 and all("not offered" in n.detail for n in notes)
    assert passwords.asked == 0


# ── Follow-ups (#426) ───────────────────────────────────────────────────────


def test_an_unreadable_cmdline_is_unknown_and_withholds_the_offer():
    # A node already running kho=off must not be offered the fix again just
    # because its command line could not be read.
    unread = reads(cmdline_read=False, cmdline=[])
    for check in ("cma-signature", "kernel-known-issues"):
        found = judge(check, unread)
        assert found.status == "unknown"
        assert "/proc/cmdline could not be read" in found.detail
        assert kernel_checks.fix_of(found) == ("", "")
        assert found.verdict != NEEDS_DECISION
        assert doctor_repairs.row_for(found) is None


def test_the_word_with_no_drop_in_does_not_claim_it_was_set_by_hand():
    # After a removal and before the reboot the word is still on the running
    # command line: the wording leaves room for that.
    found = judge("cma-signature", reads(cmdline=["ro", "kho=off"]))
    assert found.status == "ok"
    assert "removed" in found.detail and "restarted" in found.detail


def test_a_human_line_is_appended_to_the_remedy_not_substituted():
    bare = env_for(helper_up=False, agent_up=True, ssh=False, auth=True)
    found = offered()
    settled = doctor_repairs.settle(found, bare)
    assert settled.verdict == NEEDS_HUMAN
    assert found.remedy and found.remedy in settled.remedy
    assert "update-grub" in settled.remedy
    # Settled twice, the lines are not repeated.
    assert doctor_repairs.settle(settled, bare).remedy.count("update-grub") == 1


def test_the_uptime_hint_reports_rather_than_prescribes():
    assert "Reported" in kernel_checks.UPTIME_HINT


@pytest.mark.asyncio
async def test_a_restore_only_request_keeps_the_offer_not_attempted_line(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    _, report = await node_of(
        agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=False,
        unfixes=["kho-off"],
    )
    checks = {r.check: r for r in treated.repairs}
    # The restore is not offered, and the finding that offers the apply is
    # still reported as not attempted.
    assert any("not offered" in r.detail for r in treated.repairs)
    assert any("not attempted" in r.detail for r in treated.repairs)
    assert checks
