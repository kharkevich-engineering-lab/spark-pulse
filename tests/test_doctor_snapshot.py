"""The doctor's findings, pinned (#366).

The node-local checks moved from shell text sent to the agent to typed reads
the agent takes itself. The findings an operator reads must not change with
the transport, so this pins what the doctor says about simulated nodes — a
Spark, the lab workstation and a few ways of being broken — against
``tests/golden/doctor_findings.json``, captured from the shell-probe
implementation before it was removed.

Regenerate deliberately with ``UPDATE_DOCTOR_SNAPSHOT=1 pytest
tests/test_doctor_snapshot.py`` and read the diff: a changed finding is a
changed product, not a changed fixture.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from spark_pulse.agent.bootstrap import NodeAccess
from spark_pulse.agent import doctor
from spark_pulse.agent.doctor import diagnose
from spark_pulse.agent.doctor_checks import FabricRecord
from spark_pulse.agent.node_tuning import TUNING_IDS
from spark_pulse.mock import profiles
from tests.agent_bootstrap_fixtures import USER, make_node
from tests.test_agent_doctor import _simulated_helper, install  # noqa: F401

pytestmark = pytest.mark.asyncio

GOLDEN = Path(__file__).parent / "golden" / "doctor_findings.json"


def _spark(tmp_path):
    return make_node(tmp_path, profile=profiles.SPARK)


def _workstation(tmp_path):
    return make_node(tmp_path, profile=profiles.WORKSTATION, machine="x86_64")


def _bare_spark(tmp_path):
    return make_node(tmp_path)


def _docker_down(tmp_path):
    return make_node(tmp_path, docker_running=False)


def _foreign_caches(tmp_path):
    node = make_node(tmp_path)
    node.foreign_owned = {"~/.cache/vllm": 12, "~/.triton": 20000}
    return node


def _clock_and_privilege(tmp_path):
    node = make_node(tmp_path)
    node.clock_skew = 600.0
    node.agent_dropins = {"nmcli"}
    return node


def _sudo_blocked(tmp_path):
    node = make_node(tmp_path)
    node.no_new_privileges = True
    return node


def _fabric_faults(tmp_path):
    node = make_node(tmp_path)
    node.with_port_down().with_link_errors("symbol_error", 5)
    return node


def _fabric_node(tmp_path):
    node = make_node(tmp_path)
    node.addresses["enp1s0f0np0"] = "192.168.100.11/24"
    return node


def _fabric_down(tmp_path):
    node = _fabric_node(tmp_path)
    node.with_port_down("rocep1s0f1").with_link_errors("symbol_error", 5)
    node.with_mtu_mismatch(1500, "rocep1s0f0")
    return node


def _low_disk(tmp_path):
    node = make_node(tmp_path)
    node.free_bytes = 2 * 1024**3
    return node


def _gpu_xid(tmp_path):
    node = make_node(tmp_path)
    node.with_xid(79, 2).with_xid(13)
    return node


def _gpu_log_unreadable(tmp_path):
    node = make_node(tmp_path)
    node.with_journal_unreadable()
    return node


def _gpu_stack_stale(tmp_path):
    node = make_node(tmp_path)
    node.with_cdi_driver("575.51.03").with_persistence(False)
    return node


def _gpu_persistence_not_reported(tmp_path):
    node = make_node(tmp_path)
    node.with_persistence_not_reported()
    return node


def _host_ntp_off(tmp_path):
    node = make_node(tmp_path)
    node.with_ntp_off()
    return node


def _host_unsynced(tmp_path):
    node = make_node(tmp_path)
    node.with_clock_unsynced()
    return node


def _host_disks_full(tmp_path):
    node = make_node(tmp_path)
    node.with_model_disk_free(1024**3).with_engine_root_free(2 * 1024**3)
    return node


def _host_inodes_gone(tmp_path):
    node = make_node(tmp_path)
    node.with_inodes_free(120)
    return node


def _host_storage_and_swap(tmp_path):
    node = make_node(tmp_path)
    node.with_docker_storage("vfs").with_swap(8 * 1024 * 1024, 3 * 1024 * 1024)
    return node


def _host_nvme_hot(tmp_path):
    node = make_node(tmp_path)
    node.with_nvme_hot(81.0)
    return node


def _host_nvme_failing(tmp_path):
    node = make_node(tmp_path)
    node.with_nvme_failing()
    return node


def _host_sources_unreadable(tmp_path):
    node = make_node(tmp_path, docker_running=False)
    node.with_nvme("nvme0", state="")
    return node


def _kernel_regression(tmp_path):
    node = make_node(tmp_path)
    node.with_kernel("7.0.0-1019-nvidia").with_kho_cma_signature()
    return node


def _kernel_fix_pending(tmp_path):
    node = make_node(tmp_path)
    node.with_kernel("7.0.0-1019-nvidia").with_kho_cma_signature()
    node.with_kho_snippet().with_cmdline("ro quiet")
    return node


def _kernel_fix_applied(tmp_path):
    node = make_node(tmp_path)
    node.with_kernel("7.0.0-1019-nvidia").with_kho_cma_signature()
    node.with_kho_snippet().with_cmdline("kho=off")
    return node


SCENARIOS = {
    "spark": _spark,
    "workstation": _workstation,
    "bare": _bare_spark,
    "docker-down": _docker_down,
    "foreign-caches": _foreign_caches,
    "clock-and-privilege": _clock_and_privilege,
    "sudo-blocked": _sudo_blocked,
    "fabric-faults": _fabric_faults,
    "fabric-recorded": _fabric_node,
    "fabric-down": _fabric_down,
    "low-disk": _low_disk,
    "gpu-xid": _gpu_xid,
    "gpu-log-unreadable": _gpu_log_unreadable,
    "gpu-stack-stale": _gpu_stack_stale,
    "gpu-persistence-not-reported": _gpu_persistence_not_reported,
    "host-ntp-off": _host_ntp_off,
    "host-unsynced": _host_unsynced,
    "host-disks-full": _host_disks_full,
    "host-inodes-gone": _host_inodes_gone,
    "host-storage-and-swap": _host_storage_and_swap,
    "host-nvme-hot": _host_nvme_hot,
    "host-nvme-failing": _host_nvme_failing,
    "host-sources-unreadable": _host_sources_unreadable,
    "kernel-regression": _kernel_regression,
    "kernel-fix-pending": _kernel_fix_pending,
    "kernel-fix-applied": _kernel_fix_applied,
}

KEYS = (
    "check",
    "status",
    "detail",
    "verdict",
    "remedy",
    "channel",
    "category",
    "tier",
    "install",
)


def _dump(report) -> list[dict]:
    rows = []
    for f in report.findings:
        row = {k: getattr(f, k) for k in KEYS}
        # The node's id is minted per enrolment.
        row["detail"] = re.sub(r"\b[0-9a-f]{32}\b", "<node-id>", row["detail"])
        row["tuning"] = f.tuning
        rows.append(row)
    return sorted(rows, key=lambda r: r["check"])


async def _findings(agent_server, agent_fleet, agent_bundle, node, *, ssh: bool):

    report = await install(agent_server, agent_fleet, node, agent_bundle)
    return _dump(
        await diagnose(
            agent_server,
            report.node_id,
            access=NodeAccess(host=node.host, username=USER) if ssh else None,
            connector=agent_fleet,
            tunings=list(TUNING_IDS),
        )
    )


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("ssh", [True, False], ids=["ssh", "agent-only"])
async def test_the_doctor_says_what_it_said_before(
    name, ssh, agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    profiles.reset()
    if name.startswith("fabric-") and name != "fabric-faults":
        record = FabricRecord(
            "enp1s0f0np0", ("rocep1s0f0",), ("192.168.100.11",), ("192.168.100.12",)
        )
        monkeypatch.setattr(doctor, "fabric_record_for", lambda *a, **k: record)
    node = SCENARIOS[name](tmp_path)
    found = await _findings(agent_server, agent_fleet, agent_bundle, node, ssh=ssh)
    profiles.reset()
    key = f"{name}/{'ssh' if ssh else 'agent-only'}"
    golden = json.loads(GOLDEN.read_text()) if GOLDEN.exists() else {}
    if os.environ.get("UPDATE_DOCTOR_SNAPSHOT"):
        golden[key] = found
        GOLDEN.write_text(json.dumps(golden, indent=1, sort_keys=True) + "\n")
    assert json.loads(json.dumps(found, default=str)) == golden[key]
