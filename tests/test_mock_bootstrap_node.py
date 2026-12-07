"""The simulated node's fault matrix: each injector changes the answers it
names, the default node is a healthy DGX Spark, and the two channels (SSH and
``RunHostProbe``) agree."""

from __future__ import annotations

import pytest

from spark_pulse.mock import profiles
from spark_pulse.mock.bootstrap_node import (
    SimulatedFleet,
    _probe_answer,
    skewed_pair,
    spark_like_node,
)

USER = "alex"

#: Every read the signals table answers, one per fact the later checks use.
READS = {
    "kernel": "uname -r",
    "meminfo": "cat /proc/meminfo",
    "swaps": "cat /proc/swaps",
    "vmstat": "cat /proc/vmstat",
    "uptime": "uptime",
    "journal": "journalctl -k --no-pager -n 200",
    "smi": "nvidia-smi --query-gpu=driver_version,persistence_mode "
    "--format=csv,noheader",
    "ctk": "nvidia-ctk --version",
    "cdi": "nvidia-ctk cdi list",
    "ethtool_i": "ethtool -i enp1s0f0np0",
    "ethtool_s": "ethtool -S enp1s0f0np0",
    "mtu": "cat /sys/class/net/enp1s0f1np1/mtu",
    "ports": "ls /sys/class/infiniband",
    "state": "cat /sys/class/infiniband/rocep1s0f0/ports/1/state",
    "phys": "cat /sys/class/infiniband/rocep1s0f0/ports/1/phys_state",
    "rate": "cat /sys/class/infiniband/rocep1s0f0/ports/1/rate",
    "counter": "cat /sys/class/infiniband/rocep1s0f0/ports/1/counters/port_rcv_errors",
    "hw_counter": "cat /sys/class/infiniband/rocep1s0f0/ports/1/hw_counters/out_of_buffer",
    "ntp": "timedatectl show -p NTPSynchronized --value",
    "docker": "docker info --format '{{.Driver}} {{.DockerRootDir}}'",
    "nvme_list": "ls /sys/class/nvme",
    "nvme_model": "cat /sys/class/nvme/nvme0/model",
    "nvme_fw": "cat /sys/class/nvme/nvme0/firmware_rev",
    "nvme_state": "cat /sys/class/nvme/nvme0/state",
    "nvme_temp": "cat /sys/class/nvme/nvme0/hwmon1/temp1_input",
    "nvme_crit": "cat /sys/class/nvme/nvme0/hwmon1/temp1_crit",
    "nvme_alarm": "cat /sys/class/nvme/nvme0/hwmon1/temp1_alarm",
}


def make(tmp_path, name="n", host="10.1.0.1", **kwargs):
    return spark_like_node(host, tmp_path / name, password="pw", **kwargs)


def snapshot(node) -> dict[str, tuple[int, str]]:
    return {key: _probe_answer(node, USER, cmd) for key, cmd in READS.items()}


def changed(before, after) -> set[str]:
    return {key for key in before if before[key] != after[key]}


async def over_ssh(node, command: str):
    fleet = SimulatedFleet({node.host: node})
    session = await fleet.connect(node.host, USER, password="pw")
    return await session.run(command)


def test_the_default_node_is_a_healthy_spark(tmp_path):
    answers = snapshot(make(tmp_path))
    assert answers["kernel"] == (0, "6.17.0-1021-nvidia\n")
    assert "CmaTotal:" in answers["meminfo"][1] and "CmaFree:" in answers["meminfo"][1]
    assert answers["journal"] == (0, "-- No entries --\n")
    assert answers["smi"] == (0, "580.95.05, Enabled\n")
    assert answers["state"] == (0, "4: ACTIVE\n")
    assert answers["ntp"] == (0, "yes\n")
    assert answers["docker"] == (0, "overlayfs /var/lib/docker\n")
    assert answers["mtu"] == (0, "9000\n")
    assert answers["swaps"][1].count("\n") == 1  # the header and nothing else


@pytest.mark.parametrize(
    ("inject", "touches"),
    [
        (lambda n: n.with_kernel("7.0.0-1019-nvidia"), {"kernel"}),
        (lambda n: n.with_cma_signature(), {"meminfo", "journal"}),
        (lambda n: n.with_xid(79, 2), {"journal"}),
        (lambda n: n.with_journal_line("hello"), {"journal"}),
        (lambda n: n.with_journal_unreadable(), {"journal"}),
        (lambda n: n.with_driver("590.10.01"), {"smi"}),
        (lambda n: n.with_persistence(False), {"smi"}),
        (lambda n: n.with_toolkit("1.19.0"), {"ctk"}),
        (lambda n: n.with_cdi([]), {"cdi"}),
        (lambda n: n.with_clock_unsynced(), {"ntp"}),
        (lambda n: n.with_port_down(), {"state", "phys"}),
        (lambda n: n.with_link_rate("100 Gb/sec (2X HDR)"), {"rate"}),
        (lambda n: n.with_mtu_mismatch(1500, "rocep1s0f1"), {"mtu"}),
        (lambda n: n.with_link_errors("rx_crc_errors_phy", 9), {"ethtool_s"}),
        (lambda n: n.with_rdma_counter("port_rcv_errors", 3), {"counter"}),
        (lambda n: n.with_rdma_counter("out_of_buffer", 5, hw=True), {"hw_counter"}),
        (lambda n: n.with_swap(8_388_608, 1_048_576), {"meminfo", "swaps"}),
        (lambda n: n.with_swap_activity(10, 20), {"vmstat"}),
        (lambda n: n.with_docker_storage("vfs", "/data/docker"), {"docker"}),
        (lambda n: n.with_nvme(firmware_rev="9"), {"nvme_fw"}),
        (lambda n: n.with_nvme_hot(80.0), {"nvme_temp"}),
        (lambda n: n.with_nvme_failing(), {"nvme_state", "nvme_alarm"}),
        (lambda n: n.with_uptime(60), {"uptime"}),
    ],
)
def test_each_injector_changes_exactly_the_answers_it_names(tmp_path, inject, touches):
    node = make(tmp_path)
    before = snapshot(node)
    assert inject(node) is node
    assert changed(before, snapshot(node)) == touches
    # Another node is untouched by this node's fault.
    assert snapshot(make(tmp_path, "m", "10.1.0.2")) == before


def test_the_cma_signature_names_the_allocator_and_the_exhausted_pool(tmp_path):
    node = make(tmp_path).with_cma_signature()
    assert _cma(_probe_answer(node, USER, READS["meminfo"])[1], "CmaFree") == 0
    assert "cma_alloc" in _probe_answer(node, USER, READS["journal"])[1]


def test_an_xid_is_one_journal_line_per_occurrence(tmp_path):
    node = make(tmp_path).with_xid(79, 3)
    text = _probe_answer(node, USER, READS["journal"])[1]
    assert text.count("NVRM: Xid") == 3 and "): 79," in text


def test_an_unreadable_journal_is_refused_not_empty(tmp_path):
    node = make(tmp_path).with_journal_unreadable()
    code, text = _probe_answer(node, USER, READS["journal"])
    assert code == 1 and "insufficient permissions" in text


def test_a_port_down_is_one_port(tmp_path):
    node = make(tmp_path).with_port_down("rocep1s0f1")
    assert _probe_answer(node, USER, READS["state"]) == (0, "4: ACTIVE\n")
    other = "cat /sys/class/infiniband/rocep1s0f1/ports/1/state"
    assert _probe_answer(node, USER, other) == (0, "1: DOWN\n")


def test_cmdline_extras_are_appended_to_the_nodes_file(tmp_path):
    node = make(tmp_path).with_cmdline("kho=off")
    code, text = _probe_answer(node, USER, "cat /proc/cmdline")
    assert code == 0 and text.endswith("splash kho=off\n")


def test_the_docker_unit_journal_is_not_the_kernel_journal(tmp_path):
    node = make(tmp_path).with_xid(79, 1)
    code, text = _probe_answer(node, USER, "journalctl -u docker --no-pager -n 20")
    assert code == 0 and "Xid" not in text


async def test_both_channels_give_the_same_answers(tmp_path):
    node = make(tmp_path).with_kernel("7.0.0-1019-nvidia").with_xid(79, 1)
    node.with_port_down().with_clock_unsynced().with_swap(1024, 10)
    for key in ("kernel", "journal", "state", "ntp", "meminfo", "smi", "docker"):
        ssh = await over_ssh(node, READS[key])
        code, text = _probe_answer(node, USER, READS[key])
        assert (ssh.returncode, ssh.stdout) == (code, text), key


async def test_an_unreadable_journal_is_refused_over_ssh_too(tmp_path):
    node = make(tmp_path).with_journal_unreadable()
    refused = await over_ssh(node, READS["journal"])
    assert refused.returncode == 1 and "insufficient permissions" in refused.stderr


def test_the_workstation_is_an_x86_box_with_no_cma(tmp_path):
    node = make(tmp_path, "ws", "10.1.0.9", profile=profiles.WORKSTATION)
    answers = snapshot(node)
    assert answers["kernel"] == (0, "6.8.0-45-generic\n")
    assert _cma(answers["meminfo"][1], "CmaTotal") == 0
    assert answers["smi"][1].startswith("550.120")
    assert answers["kernel"] != snapshot(make(tmp_path))["kernel"]


def test_the_spark_profile_is_the_default(tmp_path):
    bare = snapshot(make(tmp_path))
    spark = snapshot(make(tmp_path, "sp", "10.1.0.8", profile=profiles.SPARK))
    for key in ("kernel", "smi", "ctk", "docker"):
        assert bare[key] == spark[key]


def test_the_skewed_pair_differs_where_the_fleet_check_looks(tmp_path):
    fleet = skewed_pair(tmp_path)
    differing = changed(snapshot(fleet["10.0.0.1"]), snapshot(fleet["10.0.0.2"]))
    assert differing == {"kernel", "smi", "ctk", "docker", "nvme_fw"}


def _cma(meminfo: str, key: str) -> int:
    row = next(line for line in meminfo.splitlines() if line.startswith(key + ":"))
    return int(row.split()[1])


async def test_docker_info_over_ssh_obeys_the_socket_permission(tmp_path):
    node = make(tmp_path)
    node.docker_socket_users.clear()  # the login user is not in the docker group
    refused = await over_ssh(node, READS["docker"])
    assert refused.returncode == 1 and "permission denied" in refused.stderr
    node.docker_socket_users.add(USER)
    allowed = await over_ssh(node, READS["docker"])
    assert (allowed.returncode, allowed.stdout) == (0, "overlayfs /var/lib/docker\n")


async def test_one_docker_truth_across_both_channels_and_the_runtime_probe(tmp_path):
    from spark_pulse.tools.backends import runtime_checks

    node = make(tmp_path).with_docker_storage("vfs", "/data/docker")
    ssh = await over_ssh(node, READS["docker"])
    assert (ssh.returncode, ssh.stdout) == _probe_answer(node, USER, READS["docker"])
    assert ssh.stdout == "vfs /data/docker\n"
    runtime = _probe_answer(node, USER, runtime_checks.DOCKER_COMMAND)[1]
    assert runtime.split("|")[1] == "/data/docker"


def test_a_podman_profile_has_no_docker_info(tmp_path):
    node = make(tmp_path, "ws", "10.1.0.9", profile=profiles.WORKSTATION)
    code, _ = _probe_answer(node, USER, READS["docker"])
    assert code == 127
    assert node.signals.docker_root.endswith("containers/storage")


async def test_uptime_is_one_fact_in_every_format(tmp_path):
    node = make(tmp_path).with_uptime(60)
    assert (await over_ssh(node, "uptime -s")).stdout == "2026-12-07 09:59:00\n"
    assert (await over_ssh(node, "uptime -p")).stdout == "up 1 minute\n"
    assert (await over_ssh(node, "cat /proc/uptime")).stdout.startswith("60.00")
    assert " up 1 min," in (await over_ssh(node, "uptime")).stdout
    long = make(tmp_path, "l", "10.1.0.3").with_uptime(3 * 86400 + 4 * 3600 + 120)
    assert (await over_ssh(long, "uptime -p")).stdout == (
        "up 3 days, 4 hours, 2 minutes\n"
    )
    assert _probe_answer(node, USER, "uptime --since")[0] == 127


def test_the_probe_reads_only_the_first_pipeline_stage(tmp_path):
    node = make(tmp_path).with_kernel("7.0.0")
    assert _probe_answer(node, USER, "uname -r | cut -d. -f1") == (0, "7.0.0\n")


def test_kernel_journal_formats(tmp_path):
    node = make(tmp_path, host="10.1.0.4").with_journal_line("boom")
    default = _probe_answer(node, USER, "journalctl -k --no-pager")[1]
    assert default == f"Dec 07 10:00:00 {node.hostname} kernel: boom\n"
    mono = _probe_answer(node, USER, "journalctl -k -o short-monotonic")[1]
    assert mono.startswith("[12345.000000] ") and "kernel: boom" in mono
    iso = _probe_answer(node, USER, "journalctl -k -o short-iso --since=-1h")[1]
    assert iso.startswith("2026-12-07T10:00:00+0000 ")
