"""What kind of machine a simulated node is (#174).

Simulation had one machine: a DGX Spark — aarch64, one GB10 whose memory is
the host's (``[N/A]`` from ``nvidia-smi``), Docker. Everything added for a
workstation — discrete GPU memory (#171), recipe fit by memory (#173), the
x86_64 agent (#170), rootless Podman and its checks (#165–#168) — only ran on
the one desktop that has one, and CI never saw it.

So a simulated node has a profile, and the two there are describe real
machines, not convenient ones:

* :data:`SPARK` is the simulated node as it always was. It reports no agent
  facts, exactly as before — simulation has no agent — so nothing that reads a
  Spark in simulation changes.
* :data:`WORKSTATION` is the lab desktop the Podman spike (#165) ran on, with
  the numbers its agent reported: an RTX 3060 with 12 GiB of its own memory,
  24 CPUs, 94 GiB of host memory, rootless Podman 4.9.3 with a CDI spec, and
  ``linux/amd64``. It reports facts, the way a connected agent does, so the
  paths keyed on them (the runtime checks, the platform a recipe needs) run.

* :data:`MAC_MINI_M6` and :data:`MAC_M4_PRO` are the two Macs the macOS work was
  measured on (#515): a Metal GPU whose memory is the host's, no container
  runtime, no helper, and macOS's own memory pressure in place of PSI.

Selected per node by address with :func:`use`, or for every node with
``SPARK_PULSE_SIM_PROFILE=workstation`` (read on each ask, so a simulation
backend started with it is a workstation fleet).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

__all__ = [
    "NodeProfile",
    "PROFILES",
    "OFFLINE",
    "SPARK",
    "SPARK_WITH_HELPER",
    "SPARK_WITHOUT_HELPER",
    "WORKSTATION",
    "FLEETS",
    "FLEET_PROFILES",
    "MAC_M4_PRO",
    "MAC_MINI_M6",
    "MacReadings",
    "fleet_name",
    "profile_for",
    "reset",
    "use",
]

GiB = 1024**3
MiB = 1024**2


@dataclass(frozen=True)
class MacReadings:
    """What only a Mac's agent reports."""

    gpu_cores: int
    #: Metal's ``recommendedMaxWorkingSetSize``.
    working_set_bytes: int
    gpu_in_use_bytes: int
    wired_bytes: int
    compressed_bytes: int
    available_percent: int
    swap_used_bytes: int = 0
    #: ``kern.memorystatus_vm_pressure_level``: 1 normal, 2 warning, 4 critical.
    pressure_level: int = 1
    #: ``pmset``'s idle minutes before sleep, 0 for never.
    sleep_minutes: int = 0
    #: Whether macOS logs somebody in by itself after a boot.
    auto_login: bool = True
    #: ``NSProcessInfo.thermalState``: 0 nominal to 3 critical.
    thermal_state: int = 0


@dataclass(frozen=True)
class NodeProfile:
    """One kind of machine: what its probes, stats and facts answer."""

    name: str
    #: Whether the node reports agent facts. A Spark in simulation never did.
    reports_facts: bool
    platform: str
    cpu_count: int
    memory_total_bytes: int
    memory_available_bytes: int
    gpu_name: str
    gpu_uuid: str
    #: ``None`` when the GPU's memory is the host's and ``nvidia-smi`` says
    #: ``[N/A]`` — a GB10. A number is a card with memory of its own.
    gpu_memory_total_bytes: int | None
    gpu_memory_used_bytes: int | None
    #: ``None`` where the driver publishes none: a GB10's NVML answers
    #: ``NotSupported`` for the limit, and absent is not unlimited.
    gpu_power_limit_watts: float | None
    container_runtime: str
    runtime_version: str
    rootless: bool
    cdi_devices: tuple[str, ...] = ()
    #: What NVML reads on this GPU (#251). The Spark's are taken from the
    #: recorded GB10 fixtures (``agent/tests/fixtures/nvml/``); the workstation
    #: has no recording (#245 did not run on it), so its figures are plausible
    #: ones for an idle RTX 3060. ``gpu_source`` is what the agent reports.
    gpu_utilization_percent: float = 12.0
    #: How busy the CPUs read: all together, and the busiest core.
    cpu_percent: float = 6.0
    cpu_busiest_core_percent: float = 31.0
    #: The hottest sensor the node publishes (a GB10 reads its GPU well below it).
    hottest_sensor_celsius: float | None = 68.0
    hottest_sensor_name: str = "acpitz (thermal_zone3)"
    gpu_temperature_celsius: float = 41.0
    gpu_power_watts: float = 46.5
    gpu_source: str = "nvml"
    #: The rest of what the sensor reads (#304), ``None`` where the device
    #: answers ``NotSupported``. The Spark's come from the GB10 recording; the
    #: workstation's are #484's and left absent until it has one.
    gpu_graphics_clock_mhz: int | None = None
    gpu_graphics_clock_max_mhz: int | None = None
    gpu_sm_clock_mhz: int | None = None
    gpu_sm_clock_max_mhz: int | None = None
    gpu_video_clock_mhz: int | None = None
    gpu_video_clock_max_mhz: int | None = None
    gpu_mem_clock_mhz: int | None = None
    gpu_mem_clock_max_mhz: int | None = None
    gpu_performance_state: str | None = None
    #: ``None`` is not measured; ``()`` is measured, none active.
    gpu_throttle_reasons: tuple[str, ...] | None = None
    gpu_ecc_corrected: int | None = None
    gpu_ecc_uncorrected: int | None = None
    gpu_energy_millijoules: int | None = None
    gpu_pcie_gen: int | None = None
    gpu_pcie_width: int | None = None
    gpu_cuda_driver_version: str | None = None
    #: What ``podman info`` would call the image store, for the disk check.
    store_root: str = ""
    #: ``getconf PAGESIZE`` and ``/proc/buddyinfo``, for the memory shape.
    page_size_bytes: int = 4096
    buddyinfo: str = ""
    #: What a tidy of this node's memory costs, in seconds of the node's time.
    #: A tidy asked with a shorter deadline writes and then times out, so the
    #: caller does not know it did (``not_confirmed``).
    tidy_seconds: float = 0.0
    #: How long a tidied node keeps its better shape before it reads as it did
    #: (a build on a real node used up the gain within a minute); 0 keeps it.
    refragment_seconds: float = 60.0
    #: What the OS runs besides the engine, for the doctor's node clean-ups:
    #: ``systemctl get-default``, the units present with the memory each holds
    #: (MiB), the snaps installed, and ``vm.watermark_boost_factor``. A bare
    #: ``system_units`` is a server with none of it.
    default_target: str = "multi-user.target"
    system_units: tuple[tuple[str, int], ...] = ()
    snaps: tuple[str, ...] = ()
    watermark_boost: int | None = None
    #: ``vm.swappiness``; ``None`` is a node whose file is not there.
    swappiness: int | None = None
    #: ``/proc/cmdline``; DGX OS boots with ``splash``.
    cmdline: str = "BOOT_IMAGE=/boot/vmlinuz root=/dev/nvme0n1p2 ro quiet splash"
    #: The kernel and GPU stack the node reports, for the doctor's Spark-only
    #: checks: DGX OS's kernel with a CMA pool, or a stock Ubuntu one with none.
    kernel_release: str = "6.17.0-1021-nvidia"
    cma_total_kb: int = 1_048_576
    driver_version: str = "580.95.05"
    ctk_version: str = "1.18.0"
    #: ConnectX ports (RDMA device, netdev), the NVMe drive and swap. A Spark has
    #: two ports, a 4 TB Samsung and no swap; a desktop has none of the ports.
    rdma_ports: tuple[tuple[str, str], ...] = (
        ("rocep1s0f0", "enp1s0f0np0"),
        ("rocep1s0f1", "enp1s0f1np1"),
    )
    nvme_model: str = "Samsung SSD 990 PRO 4TB"
    nvme_firmware: str = "4B2QJXD7"
    swap_kb: int = 0
    #: ``/proc/pressure/memory`` as ``(some, full)`` lines of
    #: ``(avg10, avg60, avg300, total_us)``, and the ``/proc/vmstat`` counters
    #: the pressure sampler reads. ``None`` pressure is a kernel booted with
    #: ``psi=0``.
    pressure: (
        tuple[tuple[float, float, float, int], tuple[float, float, float, int]] | None
    ) = (
        (0.42, 0.31, 0.12, 8_412_000),
        (0.05, 0.04, 0.01, 1_230_000),
    )
    vm_counters: tuple[tuple[str, int], ...] = (
        ("allocstall_normal", 1_204),
        ("allocstall_movable", 37),
        ("compact_stall", 412),
        ("compact_fail", 96),
        ("oom_kill", 0),
        ("pgmajfault", 88_120),
        ("pswpin", 0),
        ("pswpout", 0),
    )
    extra_facts: dict[str, Any] = field(default_factory=dict)
    #: False simulates an agent older than the ``tilde_paths`` capability.
    tilde_paths: bool = True
    #: The agent user's home, as ``NodeFacts.home``. Replication places a copy
    #: under it, and an agent that reports facts without one is refused, so
    #: every profile that reports facts must have one.
    home: str = "/home/spark"
    #: Whether the node reaches the internet: the Hub and the registries (#295).
    online: bool = True
    #: The privileged helper's units on this node (#249): unit name (``SERVE``,
    #: ``ACTIONS``) -> state (``RUNNING``, ``STOPPED``, ``ABSENT``,
    #: ``INCOMPATIBLE``, ``REFUSED``, ``UNKNOWN``). A unit not named is
    #: ``UNKNOWN``, and empty is both: an agent too old to have the helper ops,
    #: which is what every profile was before and why none of them changes.
    helper_units: Mapping[str, str] = field(default_factory=dict)
    #: The capabilities a running helper reports. ``None`` is every action the
    #: simulated helper has a handler for (``mock/helper_sim.py``).
    helper_capabilities: tuple[str, ...] | None = None
    #: Capabilities a running helper knows and cannot offer on this machine, as
    #: ``(capability, reason)``: what its ``Hello`` reports as ``unavailable``.
    helper_unavailable: tuple[tuple[str, str], ...] = ()
    #: The ``update_mode`` a running helper reports (#356): ``unsigned`` is what
    #: every release does until signing lands, with root's switch on.
    helper_update_mode: str = "unsigned"
    #: The eBPF probes the simulated ``serve`` unit attached (#255), reported as
    #: capabilities beside its actions'. One that could not attach is a
    #: ``helper_unavailable`` entry instead, with the kernel's reason.
    helper_ebpf: tuple[str, ...] = ()
    #: Whether the sudoers drop-in for the memory writes is installed (#259):
    #: what `CompactMemory` falls back to when the helper's `actions` unit is
    #: not running. Every profile has it, as every installed agent does today.
    memory_sudo: bool = True
    #: Host events this node's agent ring starts with (#254): dicts with
    #: ``kind`` and optionally ``source``, ``severity``, ``pid``, ``comm``,
    #: ``container_id``, ``detail`` and ``time_unix_ms``. Fed to ``GetHostEvents``.
    #: One with ``source: sensor`` is the GPU sensor's (an Xid, #317) and goes
    #: into its ring, not the helper's.
    host_events: tuple[Mapping[str, Any], ...] = ()
    #: Why the GPU sensor's event watcher is not watching (#317), as the agent
    #: reports it; empty is watching, for a profile whose ``gpu_source`` is
    #: ``nvml``.
    gpu_events_unavailable: str = ""
    #: What the helper's reclaim probe aggregated over the last minute (#256):
    #: dicts with ``container_id``, ``kind`` (``reclaim`` / ``compaction``),
    #: ``count``, ``total_ns`` and ``buckets``. Only a profile whose
    #: ``helper_ebpf`` names ``ebpf.reclaim`` answers them; every other one says
    #: why it has none.
    stall_summaries: tuple[Mapping[str, Any], ...] = ()
    #: A Mac's own readings; ``None`` is a Linux node.
    mac: MacReadings | None = None

    @property
    def discrete(self) -> bool:
        return self.gpu_memory_total_bytes is not None

    def facts(self) -> Any:
        """The ``NodeFacts`` this machine's agent would send."""
        import time

        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.mock import agent_node

        extra = dict(self.extra_facts)
        extra.setdefault("home", self.home)
        # Merged, not defaulted: a profile that names capabilities of its own
        # still reports the one every current agent does.
        capabilities = list(extra.get("capabilities") or [])
        if self.tilde_paths and "tilde_paths" not in capabilities:
            capabilities.append("tilde_paths")
        extra["capabilities"] = capabilities
        if self.mac is not None:
            extra.setdefault("docker_version", "")
            extra.setdefault("gpu_kind", "metal")
            extra.setdefault("gpu_model", self.gpu_name)
            extra.setdefault("gpu_cores", self.mac.gpu_cores)
        if self.helper_units:
            from spark_pulse.mock import helper_sim

            extra.setdefault("helper_units", helper_sim.unit_facts(self))
        if not self.online:
            # An air-gapped node has been checked and found without the
            # internet; an online one has simply not been asked (unknown).
            extra.setdefault(
                "outbound",
                pb.OutboundReach(
                    huggingface="unreachable", checked_unix=int(time.time())
                ),
            )
        return agent_node.facts(
            cpu_count=self.cpu_count,
            memory_bytes=self.memory_total_bytes,
            gpu_count=1,
            container_runtime=self.container_runtime,
            runtime_version=self.runtime_version,
            rootless=self.rootless,
            cdi_devices=list(self.cdi_devices),
            platform=self.platform,
            **extra,
        )

    def nvidia_smi_row(self) -> str:
        """``index, name, memory.total, memory.used`` (MiB), as the probe asks."""
        if self.gpu_memory_total_bytes is None:
            return f"0, {self.gpu_name}, [N/A], [N/A]"
        used = self.gpu_memory_used_bytes or 0
        return (
            f"0, {self.gpu_name}, {self.gpu_memory_total_bytes // MiB}, "
            f"{used // MiB}"
        )


SPARK = NodeProfile(
    name="spark",
    reports_facts=False,
    platform="linux/arm64",
    cpu_count=20,
    memory_total_bytes=130_000_000_000,
    # An idle Spark's own reading: ~117 of 121.6 GiB available. Lower and a
    # recipe at vLLM's default 0.9 would be refused by the launch's memory
    # check on a node no real Spark would refuse it on.
    memory_available_bytes=125_000_000_000,
    gpu_name="NVIDIA GB10",
    gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
    gpu_memory_total_bytes=None,
    gpu_memory_used_bytes=None,
    # The recording of a GB10 (#245): 57 C, 15.304 W, and no power limit.
    gpu_power_limit_watts=None,
    gpu_temperature_celsius=57.0,
    gpu_power_watts=15.304,
    # The same recording (gb10-spark-a-user): clocks and their maxima, P0, no
    # throttle reason active, the energy counter. No memory clock, ECC or
    # (meaningful) PCIe link: absent.
    gpu_graphics_clock_mhz=2405,
    gpu_graphics_clock_max_mhz=3003,
    gpu_sm_clock_mhz=2405,
    gpu_sm_clock_max_mhz=3003,
    gpu_video_clock_mhz=2080,
    gpu_video_clock_max_mhz=3003,
    gpu_performance_state="P0",
    gpu_throttle_reasons=(),
    gpu_energy_millijoules=50_648_483_783,
    gpu_cuda_driver_version="13.0",
    container_runtime="docker",
    runtime_version="",
    rootless=False,
    # What 192.168.29.60 read on 2026-11-23, 21 days up with a run loaded:
    # 4 KiB pages, 14 orders, about half the free memory in blocks of 2 MiB+.
    buddyinfo=(
        "Node 0, zone      DMA     36     34     44     51     72     64     62"
        "     34     25      5      4      7      5     10\n"
        "Node 0, zone   Normal   2195   1363   1804  14409    580    259    134"
        "     65     32     30      6      3      1      6\n"
    ),
    # DGX OS as shipped: the desktop is the default target, and everything the
    # clean-ups look at is present, enabled and running. The MiB are round
    # figures in the range a node of this kind reports, not a measurement.
    default_target="graphical.target",
    system_units=(
        ("gdm3.service", 640),
        ("bluetooth.service", 3),
        ("cups.socket", 0),
        ("cups.path", 0),
        ("cups-browsed.service", 6),
        ("cups.service", 9),
        ("snapd.socket", 0),
        ("snapd.seeded.service", 0),
        ("snapd.snap-repair.timer", 0),
        ("snapd.service", 38),
        ("dgx-dashboard.service", 214),
        ("dgx-dashboard-admin.service", 40),
        ("fwupd-refresh.timer", 0),
        ("fwupd.service", 21),
    ),
    snaps=("firefox", "snapd-desktop-integration", "gnome-42-2204", "bare", "core22"),
    watermark_boost=15000,
    swappiness=60,
)

#: The lab desktop, as its agent reported it on 2026-11-13.
WORKSTATION = NodeProfile(
    name="workstation",
    reports_facts=True,
    platform="linux/amd64",
    cpu_count=24,
    memory_total_bytes=98_495_524 * 1024,
    memory_available_bytes=75_578_688 * 1024,
    gpu_name="NVIDIA GeForce RTX 3060",
    gpu_uuid="GPU-c52a39b9-8357-e610-9835-2c7621ffb255",
    gpu_memory_total_bytes=12_288 * MiB,
    gpu_memory_used_bytes=960 * MiB,
    gpu_power_limit_watts=170.0,
    home="/home/ark",
    container_runtime="podman",
    runtime_version="4.9.3",
    rootless=True,
    cdi_devices=(
        "nvidia.com/gpu=0",
        "nvidia.com/gpu=GPU-c52a39b9-8357-e610-9835-2c7621ffb255",
        "nvidia.com/gpu=all",
    ),
    store_root="/home/ark/.local/share/containers/storage",
    # Ubuntu 24.04 on x86: the stock kernel, no CMA pool, an older driver.
    kernel_release="6.8.0-45-generic",
    cma_total_kb=0,
    driver_version="550.120",
    ctk_version="1.16.1",
    rdma_ports=(),
    nvme_model="WDC WDS100T2B0C",
    nvme_firmware="211070WD",
    swap_kb=8_388_608,
    # A Podman node runs no Docker daemon; the field is Docker's own version.
    extra_facts={"docker_version": ""},
    # An Ubuntu desktop, not DGX OS: the same desktop and print services, the
    # stock kernel boost, and no dgx-dashboard, which only DGX OS ships.
    default_target="graphical.target",
    system_units=(
        ("gdm3.service", 780),
        ("bluetooth.service", 4),
        ("cups.socket", 0),
        ("cups.path", 0),
        ("cups-browsed.service", 7),
        ("cups.service", 11),
        ("snapd.socket", 0),
        ("snapd.seeded.service", 0),
        ("snapd.snap-repair.timer", 0),
        ("snapd.service", 41),
        ("fwupd-refresh.timer", 0),
        ("fwupd.service", 18),
    ),
    snaps=("firefox", "snapd-desktop-integration", "bare", "core22"),
    watermark_boost=15000,
    swappiness=60,
)

#: A Spark with no route to the internet: the Hub and every registry refuse it
#: (#295). It reports facts, because its agent was asked and said so.
OFFLINE = replace(SPARK, name="offline", reports_facts=True, online=False)

#: A Spark whose helper is installed and answering on every unit (#249). It
#: reports facts because that is how its agent says the helper is there.
SPARK_WITH_HELPER = replace(
    SPARK,
    name="spark-with-helper",
    reports_facts=True,
    helper_units={"SERVE": "RUNNING", "ACTIONS": "RUNNING", "CACHES": "RUNNING"},
    helper_ebpf=("ebpf.oom", "ebpf.reclaim", "ebpf.rdma"),
    # What the OOM probe saw (#255): the kernel killed a process of a run's
    # container, and the allocation that triggered it was somebody else's.
    host_events=(
        {
            "kind": "mem.oom_kill",
            "pid": 4242,
            "comm": "VLLM::EngineCore",
            "severity": 3,
            "container_id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d",
            "detail": {
                "oom_score_adj": "-998",
                "rss_bytes": "103079215104",
                "total_vm_bytes": "125829120000",
                "trigger_pid": "9150",
            },
        },
        # A direct-reclaim stall of 1.8 s in the same container (#256) ...
        {
            "kind": "mem.reclaim_stall",
            "pid": 4242,
            "comm": "VLLM::EngineCore",
            "severity": 2,
            "container_id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d",
            "detail": {"kind": "reclaim", "duration_ms": "1840"},
        },
        # ... and a memory registration the fabric could not pin (#257): the
        # `reg_mr` ENOMEM that took a cluster down.
        {
            "kind": "net.rdma_reg_mr_failed",
            "pid": 4300,
            "comm": "python3",
            "severity": 3,
            "container_id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d",
            "detail": {
                "errno": "12",
                "errno_name": "ENOMEM",
                "length_bytes": "2147483648",
                "functions": "ib_umem_get,mlx5_ib_reg_user_mr",
            },
        },
    ),
    stall_summaries=(
        {
            "container_id": "5f0c1d2e3a4b5c6d7e8f9a0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e6f7a8b9c0d",
            "kind": "reclaim",
            "count": 5,
            "total_ns": 2_450_000_000,
            "buckets": [0] * 12 + [3, 1, 0, 1] + [0] * 16,
        },
        {
            "container_id": "",
            "kind": "compaction",
            "count": 2,
            "total_ns": 3_000_000,
            "buckets": [0] * 10 + [2] + [0] * 21,
        },
    ),
)

#: A Spark whose agent is current and says no helper is installed: every unit
#: ``ABSENT`` (#260). The node page and the doctor read that as a node going
#: without, not as a fault, and the memory writes fall back to the sudo rule.
SPARK_WITHOUT_HELPER = replace(
    SPARK,
    name="spark-without-helper",
    reports_facts=True,
    helper_units={"SERVE": "ABSENT", "ACTIONS": "ABSENT", "CACHES": "ABSENT"},
)

#: The Mac mini the agent was tried on: M6, 16 GB, macOS 27.0.
MAC_MINI_M6 = NodeProfile(
    name="mac-mini-m6",
    reports_facts=True,
    platform="darwin/arm64",
    cpu_count=12,
    memory_total_bytes=16 * GiB,
    memory_available_bytes=11 * GiB,
    gpu_name="Apple M6",
    gpu_uuid="",
    gpu_memory_total_bytes=None,
    gpu_memory_used_bytes=None,
    gpu_power_limit_watts=None,
    gpu_utilization_percent=3.0,
    gpu_power_watts=0.4,
    gpu_source="iokit",
    container_runtime="",
    runtime_version="",
    rootless=False,
    home="/Users/spark",
    page_size_bytes=16384,
    cma_total_kb=0,
    rdma_ports=(),
    pressure=None,
    vm_counters=(),
    memory_sudo=False,
    mac=MacReadings(
        gpu_cores=12,
        working_set_bytes=11_800 * MiB,
        gpu_in_use_bytes=310 * MiB,
        wired_bytes=1_900 * MiB,
        compressed_bytes=240 * MiB,
        available_percent=86,
    ),
)

#: The laptop: M4 Pro, 48 GB, 20 GPU cores.
MAC_M4_PRO = replace(
    MAC_MINI_M6,
    name="mac-m4-pro",
    cpu_count=14,
    memory_total_bytes=48 * GiB,
    memory_available_bytes=27 * GiB,
    gpu_name="Apple M4 Pro",
    mac=MacReadings(
        gpu_cores=20,
        working_set_bytes=36 * GiB,
        gpu_in_use_bytes=1_200 * MiB,
        wired_bytes=3_400 * MiB,
        compressed_bytes=2_100 * MiB,
        available_percent=61,
        # A laptop sleeps by itself, which the doctor warns about.
        sleep_minutes=1,
    ),
)

PROFILES = {
    profile.name: profile
    for profile in (
        SPARK,
        SPARK_WITH_HELPER,
        SPARK_WITHOUT_HELPER,
        WORKSTATION,
        OFFLINE,
        MAC_MINI_M6,
        MAC_M4_PRO,
    )
}

#: Profiles chosen per node address, over the environment's default.
_chosen: dict[str, NodeProfile] = {}


def use(address: str, profile: NodeProfile) -> None:
    """Make the simulated node at ``address`` this kind of machine."""
    _chosen[address] = profile


def reset() -> None:
    _chosen.clear()


def profile_for(address: str) -> NodeProfile:
    """The profile of the simulated node at ``address``."""
    if address in _chosen:
        return _chosen[address]
    in_fleet = FLEET_PROFILES.get(fleet_name(), {}).get(address)
    if in_fleet is not None:
        return in_fleet
    default = os.environ.get("SPARK_PULSE_SIM_PROFILE", "").strip().lower()
    if not default:
        return SPARK
    if default not in PROFILES:
        # A typo would otherwise run every node as a Spark, and whatever was
        # meant to be tested against the named machine would pass untested.
        raise ValueError(
            f"SPARK_PULSE_SIM_PROFILE={default!r} is not a profile; "
            f"use one of {', '.join(sorted(PROFILES))}"
        )
    return PROFILES[default]


#: Which machines a simulated registry holds, as opposed to what each is.
#: ``default`` is the two seeded Sparks; ``control-only`` is a dedicated
#: control node (a row marked ``schedulable: false``) beside two GPU peers
#: (#277), the fleet the scheduling tests and the HA work run over;
#: ``mixed-mac`` is a Spark and a Mac (#522). Each row is
#: (name, address, is_control_plane, schedulable).
FLEETS: dict[str, tuple[tuple[str, str, bool, bool], ...]] = {
    # The two default Sparks, both reporting one machine-id (Sparks ship
    # duplicates): the fleet the duplicate-id diagnostic is tested on. The
    # default fleet is a healthy install and has two distinct ids.
    "duplicate-id": (
        ("spark-01", "192.168.1.100", True, True),
        ("spark-02", "10.0.0.11", False, True),
    ),
    "control-only": (
        ("control-01", "192.168.1.100", True, False),
        ("spark-02", "10.0.0.11", False, True),
        ("spark-03", "10.0.0.12", False, True),
    ),
    "mixed-mac": (
        ("spark-01", "192.168.1.100", True, True),
        ("mac-mini", "10.0.0.21", False, True),
    ),
    # One of each kind, and installs of one kind only: what the Settings page
    # shows depends on which machines there are.
    "every-kind": (
        ("spark-01", "192.168.1.100", True, True),
        ("spark-02", "10.0.0.11", False, True),
        ("workstation", "10.0.0.31", False, True),
        ("mac-mini", "10.0.0.21", False, True),
    ),
    # Enough Sparks for a run that spans three or four of them.
    "four-sparks": (
        ("spark-01", "192.168.1.100", True, True),
        ("spark-02", "10.0.0.11", False, True),
        ("spark-03", "10.0.0.12", False, True),
        ("spark-04", "10.0.0.13", False, True),
    ),
    "pc-only": (("workstation", "10.0.0.31", True, True),),
    "mac-only": (("mac-mini", "10.0.0.21", True, True),),
}

#: The machines of a fleet that are not the default one, by address. They stay
#: what they are whatever ``SPARK_PULSE_SIM_PROFILE`` says the others are.
FLEET_PROFILES: dict[str, dict[str, NodeProfile]] = {
    "mixed-mac": {"10.0.0.21": MAC_MINI_M6},
    "every-kind": {"10.0.0.21": MAC_MINI_M6, "10.0.0.31": WORKSTATION},
    "pc-only": {"10.0.0.31": WORKSTATION},
    "mac-only": {"10.0.0.21": MAC_MINI_M6},
}


def fleet_name() -> str:
    """The fleet ``SPARK_PULSE_SIM_FLEET`` selects, read on each ask."""
    name = os.environ.get("SPARK_PULSE_SIM_FLEET", "").strip().lower()
    return name if name in FLEETS else ""
