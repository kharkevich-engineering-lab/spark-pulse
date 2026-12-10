"""What a simulated node answers about its own health, and how to break it.

The doctor's later checks (#267-#270) read a kernel release, ``/proc/meminfo``,
the kernel journal, ``nvidia-smi``, ethtool counters, RDMA port state, the clock,
swap, the Docker storage driver and the NVMe drive. CI covers a check only when
the simulated node can be put in that state, so the state lives here, once,
and each check's pull request names an injector instead of building a fixture.

:class:`NodeSignals` is the state, defaulting to a healthy DGX Spark;
:func:`answer` turns one command (already split into argv) into what the node
would print. :class:`~spark_pulse.mock.bootstrap_node.SimulatedNode` calls it
on both channels, so the SSH shell and the agent's ``Diagnose`` cannot disagree.
Simulation swaps the transport, never the logic: nothing here knows what a
check concludes.

Command shapes answered (a check picks one of these; extending the table is
adding a branch to :func:`answer`):

* ``uname -r``; ``uptime`` / ``uptime -s`` / ``uptime -p``; ``cat /proc/uptime``
* ``cat /proc/meminfo`` (with ``CmaTotal``/``CmaFree``), ``/proc/swaps``,
  ``/proc/vmstat``; ``cat /proc/cmdline`` is the node's own file, served by the shell's
  ``cat`` (``with_cmdline`` appends to it)
* ``journalctl -k`` with ``-n``, ``-p``, ``-g`` and ``-o`` (short, short-iso,
  short-monotonic); ``--since``/``--until``/``-b`` are accepted and not
  simulated (the ring is returned whole). Refused for a login user without
  ``adm``/``systemd-journal`` (``node.docker_journal_denied``, the one flag
  that governs ``-u docker`` too)
* ``nvidia-smi --query-gpu=driver_version,persistence_mode ...`` (any subset,
  in the order asked); ``nvidia-ctk --version``; ``nvidia-ctk cdi list``
* ``ethtool -i <dev>``, ``ethtool -S <dev>``; ``cat /sys/class/net/<dev>/mtu`` (the node's own sysfs file,
  written by ``netplan apply``; an unconfigured port is 1500)
* ``ping -c 3 -W 2 -w 6 -M do -s N <addr>`` (refused when a port's MTU is below N+28)
* ``ls /sys/class/infiniband``; ``cat /sys/class/infiniband/<dev>/ports/1/state``
  (also ``phys_state``, ``rate``, ``counters/<name>``, ``hw_counters/<name>``)
* ``timedatectl show [-p NTPSynchronized] [-p NTP] [--value]``; ``timedatectl set-ntp
  true|false`` (privileged)
* ``docker info --format '{{.Driver}} {{.DockerRootDir}}'``; ``podman info --format
  '{{.Store.GraphDriverName}} {{.Store.GraphRoot}}'`` on a Podman node
* ``ls /sys/class/nvme``; ``cat /sys/class/nvme/<n>/{model,firmware_rev,state}``;
  ``cat /sys/class/nvme/<n>/hwmon*/temp1_{input,crit,alarm}``

Injectors (each changes the answers it names and nothing else, and returns the
node so they chain): ``with_kernel``, ``with_cmdline``, ``with_cma_signature``,
``with_kho_cma_signature``, ``with_kho_snippet``,
``with_xid``, ``with_journal_line``, ``with_journal_unreadable``,
``with_driver``, ``with_persistence``, ``with_persistence_daemon_off``, ``with_toolkit``, ``with_cdi``,
``with_clock_unsynced``, ``with_ntp_off``, ``with_model_disk_free``,
``with_engine_root_free``, ``with_inodes_free``, ``with_port_down``, ``with_link_rate``,
``with_fabric_mtu``, ``with_mtu_mismatch``, ``with_link_errors``, ``with_rdma_counter``,
``with_swap``, ``with_swap_activity``, ``with_docker_storage``, ``with_nvme``,
``with_nvme_hot``, ``with_nvme_failing``, ``with_uptime``. ``skewed_pair`` (in
:mod:`spark_pulse.mock.bootstrap_node`, beside :class:`SimulatedFleet`) builds
two peers that differ, for the fleet-skew check.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from spark_pulse.agent import known_issues

if TYPE_CHECKING:  # pragma: no cover
    from spark_pulse.mock.bootstrap_node import SimulatedNode

KIB = 1024

#: The simulated node's clock, so uptime and boot time are one fact. UTC, like
#: the ``+0000`` the journal lines are stamped with, so neither depends on the
#: machine's own timezone.
NOW = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)

#: The ConnectX ports of a Spark: RDMA device -> netdev.
DEFAULT_PORTS: dict[str, str] = {
    "rocep1s0f0": "enp1s0f0np0",
    "rocep1s0f1": "enp1s0f1np1",
}

KHO_SNIPPET_PATH = "/etc/default/grub.d/99-zz-kho-off.cfg"
KHO_SNIPPET_TEXT = known_issues.SNIPPET_FILE_TEXT["kho-off"]
DEFAULT_CMDLINE = "BOOT_IMAGE=/boot/vmlinuz root=/dev/nvme0n1p2 ro quiet splash"


@dataclass
class JournalLine:
    """One kernel journal entry: text and syslog priority (0 emerg .. 7 debug)."""

    text: str
    priority: int = 6


@dataclass
class NvmeState:
    model: str = "Samsung SSD 990 PRO 4TB"
    firmware_rev: str = "4B2QJXD7"
    state: str = "live"
    temp_c: float = 41.0
    crit_c: float = 85.0
    alarm: int = 0


@dataclass
class NodeSignals:
    """Settable state, healthy DGX Spark by default."""

    kernel_release: str = "6.17.0-1021-nvidia"
    uptime_seconds: int = 3 * 86400 + 4 * 3600
    #: ``/proc/cmdline`` cannot be read (the agent reports ``cmdline_read:
    #: false`` and no words).
    cmdline_unreadable: bool = False
    mem_total_kb: int = 126_900_000
    mem_available_kb: int = 122_000_000
    cma_total_kb: int = 1_048_576
    cma_free_kb: int = 1_048_576
    #: Whether ``/proc/meminfo`` carries the CMA lines at all. A kernel with no
    #: pool has none (not reported); one with ``CmaTotal: 0 kB`` has them.
    cma_reported: bool = True
    #: What ``update-grub`` fails with (empty: it succeeds), for the doctor's
    #: kernel fix over SSH.
    update_grub_error: str = ""
    #: ``(name, size_kb, used_kb)`` per swap area; none on a healthy Spark.
    swaps: list[tuple[str, int, int]] = field(default_factory=list)
    pswpin: int = 0
    pswpout: int = 0
    journal: list[JournalLine] = field(default_factory=list)
    driver_version: str = "580.95.05"
    gpu_name: str = "NVIDIA GB10"
    #: ``None`` is a healthy node: the CDI spec was generated for the loaded
    #: driver. Anything else is the version an older spec names.
    cdi_driver_version: str | None = None
    #: Whether a CDI spec file exists (``nvidia-ctk cdi generate`` ran).
    cdi_spec_present: bool = True
    #: ``True`` and ``False`` are Enabled and Disabled; ``None`` is ``N/A``.
    persistence: bool | None = True
    #: Whether starting ``nvidia-persistenced`` turns persistence mode on (a
    #: daemon started with ``--no-persistence-mode`` does not).
    daemon_sets_persistence: bool = True
    ctk_version: str = "1.18.0"
    cdi_specs: list[str] = field(default_factory=lambda: ["nvidia.com/gpu=all"])
    ntp_synchronized: bool = True
    #: Whether the node's time service is switched on (``timedatectl show -p NTP``).
    ntp_enabled: bool = True
    #: Free bytes on the filesystems a model and an engine image land on, and
    #: free inodes on both; ``None`` is the node's own ``free_bytes`` / plenty.
    #: Seconds the node's time service has been running; ``None`` is long enough.
    time_service_age: int | None = None
    #: Reads of ``timedatectl`` that still say not synchronised before it does:
    #: a service just switched on takes a moment to find its source.
    sync_in_reads: int = 0
    #: Another time service (``chrony``) that is in charge of the clock, or None.
    other_time_service: str | None = None
    model_disk_free: int | None = None
    engine_root_free: int | None = None
    inodes_free: int | None = None
    docker_driver: str = "overlayfs"
    docker_root: str = "/var/lib/docker"
    #: ``docker`` or ``podman``: a Podman node has no ``docker info``.
    container_runtime: str = "docker"
    ports: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PORTS))
    #: RDMA device -> ``sysfs`` state line (``4: ACTIVE``) and rate.
    port_state: dict[str, str] = field(default_factory=dict)
    port_rate: dict[str, str] = field(default_factory=dict)
    ib_counters: dict[str, dict[str, int]] = field(default_factory=dict)
    ib_hw_counters: dict[str, dict[str, int]] = field(default_factory=dict)
    ethtool_stats: dict[str, dict[str, int]] = field(default_factory=dict)
    ethtool_driver: dict[str, dict[str, str]] = field(default_factory=dict)
    nvme: dict[str, NvmeState] = field(default_factory=lambda: {"nvme0": NvmeState()})

    @classmethod
    def for_profile(cls, profile: object | None) -> "NodeSignals":
        """Healthy defaults for this kind of machine (a Spark when ``None``)."""
        signals = cls()
        if profile is None:
            return signals
        signals.kernel_release = getattr(profile, "kernel_release", "")
        signals.cma_total_kb = getattr(profile, "cma_total_kb", 0)
        signals.cma_free_kb = signals.cma_total_kb
        signals.cma_reported = bool(signals.cma_total_kb)
        signals.driver_version = getattr(profile, "driver_version", "")
        signals.gpu_name = getattr(profile, "gpu_name", "") or signals.gpu_name
        signals.ctk_version = getattr(profile, "ctk_version", "")
        signals.container_runtime = getattr(profile, "container_runtime", "docker")
        store = getattr(profile, "store_root", "")
        if store:
            signals.docker_root = store
        signals.ports = dict(getattr(profile, "rdma_ports", DEFAULT_PORTS))
        drive = getattr(profile, "nvme_model", "")
        if drive:
            signals.nvme = {
                "nvme0": NvmeState(
                    model=drive, firmware_rev=getattr(profile, "nvme_firmware", "")
                )
            }
        swap_kb = getattr(profile, "swap_kb", 0)
        if swap_kb:
            signals.swaps = [("/swap.img", swap_kb, 0)]
        total = getattr(profile, "memory_total_bytes", 0)
        if total:
            signals.mem_total_kb = total // KIB
            signals.mem_available_kb = (
                getattr(profile, "memory_available_bytes", 0) // KIB
            )
        return signals

    # -- Reading ---------------------------------------------------------

    def meminfo(self) -> str:
        swap_total = sum(size for _, size, _ in self.swaps)
        swap_used = sum(used for _, _, used in self.swaps)
        rows = {
            "MemTotal": self.mem_total_kb,
            "MemFree": self.mem_available_kb // 2,
            "MemAvailable": self.mem_available_kb,
            "SwapTotal": swap_total,
            "SwapFree": swap_total - swap_used,
        }
        if self.cma_reported:  # a kernel with no CMA pool has no such lines
            rows["CmaTotal"] = self.cma_total_kb
            rows["CmaFree"] = self.cma_free_kb
        return "".join(f"{k + ':':<16}{v:>10} kB\n" for k, v in rows.items())

    def proc_swaps(self) -> str:
        head = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
        return head + "".join(
            f"{name}\t\t\t\tpartition\t{size}\t{used}\t-2\n"
            for name, size, used in self.swaps
        )

    def vmstat(self) -> str:
        return (
            "nr_free_pages 31000000\n"
            f"pswpin {self.pswpin}\n"
            f"pswpout {self.pswpout}\n"
            "oom_kill 0\n"
        )

    def timedatectl(self) -> dict[str, str]:
        if self.sync_in_reads > 0:
            self.sync_in_reads -= 1
            if self.sync_in_reads == 0:
                self.ntp_synchronized = True
        return {
            "Timezone": "Etc/UTC",
            "NTP": "yes" if self.ntp_enabled else "no",
            "NTPSynchronized": "yes" if self.ntp_synchronized else "no",
        }

    def uptime_line(self) -> str:
        days, rest = divmod(self.uptime_seconds, 86400)
        hours, minutes = divmod(rest // 60, 60)
        up = f"{days} days, " if days else ""
        span = f"{hours}:{minutes:02d}" if (days or hours) else f"{minutes} min"
        return (
            f" {NOW:%H:%M:%S} up {up}{span},  1 user,  "
            "load average: 0.10, 0.08, 0.05"
        )

    def boot_time(self) -> str:
        return f"{NOW - timedelta(seconds=self.uptime_seconds):%Y-%m-%d %H:%M:%S}"

    def uptime_pretty(self) -> str:
        days, rest = divmod(self.uptime_seconds, 86400)
        hours, minutes = divmod(rest // 60, 60)
        parts = [
            f"{n} {unit}{'' if n == 1 else 's'}"
            for n, unit in ((days, "day"), (hours, "hour"), (minutes, "minute"))
            if n
        ]
        return "up " + (", ".join(parts) or "0 minutes")


# -- The answer table ------------------------------------------------------

_IB = re.compile(r"^/sys/class/infiniband/([^/]+)/ports/1/(.+)$")
_NVME = re.compile(r"^/sys/class/nvme/(nvme\d+)/(?:hwmon\d*/)?(.+)$")
_NET_MTU = re.compile(r"^/sys/class/net/([^/]+)/mtu$")
_OK = 0
DOCKER_STORAGE_FORMAT = "{{.Driver}} {{.DockerRootDir}}"
Answer = tuple[int, str, str]


def answer(
    node: "SimulatedNode",
    parts: list[str],
    *,
    privileged: bool = False,
    user: str = "",
) -> Answer | None:
    """``(exit code, stdout, stderr)`` for one command, or ``None`` when this
    table is not what answers it."""
    signals: NodeSignals = node.signals
    if not parts:
        return None
    verb, args = parts[0], parts[1:]
    if verb == "uname" and args == ["-r"]:
        return _OK, signals.kernel_release + "\n", ""
    if verb == "uptime" and args in ([], ["-s"], ["-p"]):
        if args == ["-s"]:
            return _OK, signals.boot_time() + "\n", ""
        if args == ["-p"]:
            return _OK, signals.uptime_pretty() + "\n", ""
        return _OK, signals.uptime_line() + "\n", ""
    if verb == "journalctl" and "-k" in args:
        if node.docker_journal_denied and not privileged:
            return (
                1,
                "",
                "No journal files were opened due to insufficient permissions.\n",
            )
        text = kernel_journal(node, args)
        return _OK, text or "-- No entries --\n", ""
    if verb == "timedatectl" and args[:1] == ["show"]:
        return _OK, _timedatectl(signals, args[1:]), ""
    if verb == "timedatectl" and args in (["set-ntp", "true"], ["set-ntp", "false"]):
        if not privileged:
            return 1, "", "Failed to set ntp: Interactive authentication required.\n"
        signals.ntp_enabled = args[1] == "true"
        # A time service that is switched on finds its source in a moment.
        signals.ntp_synchronized = signals.ntp_enabled
        return _OK, "", ""
    if verb == "update-grub":
        if not privileged:
            return 1, "", "You must be root to run update-grub.\n"
        if signals.update_grub_error:
            return 1, "", signals.update_grub_error + "\n"
        return _OK, "Sourcing file `/etc/default/grub'\nDone\n", ""
    if verb == "nvidia-smi":
        return _nvidia_smi(signals, args, privileged)
    if verb == "nvidia-ctk":
        if args == ["--version"] and not signals.ctk_version:
            return 127, "", "nvidia-ctk: command not found\n"
        if args == ["--version"]:
            version = signals.ctk_version
            return _OK, f"NVIDIA Container Toolkit CLI version {version}\n", ""
        if args[:2] == ["cdi", "list"]:
            body = "".join(f"{spec}\n" for spec in signals.cdi_specs)
            return _OK, f"INFO Found {len(signals.cdi_specs)} CDI devices\n{body}", ""
        return None
    if verb == "docker" and args == ["info", "--format", DOCKER_STORAGE_FORMAT]:
        if signals.container_runtime != "docker":
            return 127, "", "docker: command not found\n"
        if not node.docker_running:
            return 1, "", "Cannot connect to the Docker daemon\n"
        if not privileged and user and user not in node.docker_socket_users:
            return (
                1,
                "",
                "permission denied while trying to connect to the Docker daemon "
                "socket at unix:///var/run/docker.sock\n",
            )
        return _OK, f"{signals.docker_driver} {signals.docker_root}\n", ""
    if verb == "podman" and args == [
        "info",
        "--format",
        "{{.Store.GraphDriverName}} {{.Store.GraphRoot}}",
    ]:
        if signals.container_runtime != "podman":
            return 127, "", "podman: command not found\n"
        return _OK, f"overlay {signals.docker_root}\n", ""
    if verb == "ethtool" and len(args) == 2 and args[0] in ("-i", "-S"):
        return _ethtool(signals, args[0], args[1])
    if verb == "ping":
        return _ping(node, args)
    if verb == "ls" and args == ["/sys/class/infiniband"]:
        return _OK, "".join(f"{dev}\n" for dev in sorted(signals.ports)), ""
    if verb == "ls" and args == ["/sys/class/nvme"]:
        return _OK, "".join(f"{name}\n" for name in sorted(signals.nvme)), ""
    if verb == "cat" and len(args) == 1:
        return _cat(node, signals, args[0])
    return None


PRIORITIES = {
    "emerg": 0,
    "alert": 1,
    "crit": 2,
    "err": 3,
    "warning": 4,
    "notice": 5,
    "info": 6,
    "debug": 7,
}


def _option(args: list[str], short: str, long: str) -> str | None:
    """``-n 5``, ``-n5``, ``--lines=5`` and ``--lines 5``, as journalctl takes them."""
    for i, arg in enumerate(args):
        if arg in (short, long) and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(long + "="):
            return arg.split("=", 1)[1]
        if arg.startswith(short) and len(arg) > len(short) and not arg.startswith("--"):
            return arg[len(short) :].lstrip("=")
    return None


def _level(text: str) -> int | None:
    return PRIORITIES.get(text) if not text.isdigit() else int(text)


def kernel_journal(node: "SimulatedNode", args: list[str]) -> str:
    """``journalctl -k`` over the node's ring, filtered the way journalctl does:
    ``-p`` first (this level and worse, or ``a..b``), then ``-g`` (smart-case
    regex), then ``-n`` keeps the last lines of what is left."""
    lines = list(node.signals.journal)
    priority = _option(args, "-p", "--priority")
    if priority:
        low, _, high = priority.partition("..")
        worst, best = _level(low), _level(high or low)
        if worst is not None and best is not None:
            lo, hi = (0, worst) if not high else sorted((worst, best))
            lines = [ln for ln in lines if lo <= ln.priority <= hi]
    pattern = _option(args, "-g", "--grep")
    if pattern:
        flags = 0 if any(c.isupper() for c in pattern) else re.IGNORECASE
        lines = [ln for ln in lines if re.search(pattern, ln.text, flags)]
    count = _option(args, "-n", "--lines")
    if count and count.lstrip("+").isdigit():
        lines = lines[-int(count) :] if int(count) else []
    output = _output_format(args)
    rendered = []
    for i, line in enumerate(lines):
        if output == "short-monotonic":
            stamp = f"[{12345 + i:>5}.000000]"
        elif output == "short-iso":
            stamp = f"2026-12-07T10:00:{i % 60:02d}+0000"
        else:
            stamp = f"Dec 07 10:00:{i % 60:02d}"
        rendered.append(f"{stamp} {node.hostname} kernel: {line.text}\n")
    return "".join(rendered)


def _output_format(args: list[str]) -> str:
    for i, arg in enumerate(args):
        if arg == "-o" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(("--output=", "-o=")):
            return arg.split("=", 1)[1]
    return "short"


def _timedatectl(signals: NodeSignals, args: list[str]) -> str:
    values = signals.timedatectl()
    wanted = [
        args[i + 1] for i, a in enumerate(args) if a == "-p" and i + 1 < len(args)
    ]
    keys = [k for k in values if not wanted or k in wanted]
    if "--value" in args:
        return "".join(f"{values[k]}\n" for k in keys)
    return "".join(f"{k}={values[k]}\n" for k in keys)


def _persistence_word(signals: NodeSignals) -> str:
    if signals.persistence is None:
        return "N/A"
    return "Enabled" if signals.persistence else "Disabled"


def _nvidia_smi(
    signals: NodeSignals, args: list[str], privileged: bool = False
) -> Answer | None:
    if args == ["-pm", "1"]:
        if not privileged:
            return 1, "", "Unable to set persistence mode: Insufficient Permissions\n"
        if signals.persistence is None:
            return 1, "", "Setting persistence mode is not supported for GPU.\n"
        signals.persistence = True
        return _OK, "Enabled persistence mode for GPU 00000000:0F:00.0.\n", ""
    if args == ["-q", "-d", "PERSISTENCE_MODE"]:
        return (
            _OK,
            "==============NVSMI LOG==============\n\n"
            f"Driver Version                            : {signals.driver_version}\n"
            "Attached GPUs                             : 1\n"
            "GPU 00000000:0F:00.0\n"
            f"    Persistence Mode                      : {_persistence_word(signals)}\n",
            "",
        )
    query = next((a.split("=", 1)[1] for a in args if a.startswith("--query-gpu=")), "")
    fields = [f for f in query.split(",") if f]
    known = {
        "driver_version": signals.driver_version,
        "persistence_mode": _persistence_word(signals),
        "name": signals.gpu_name,
    }
    if not fields or any(f not in known for f in fields):
        return None
    return _OK, ", ".join(known[f] for f in fields) + "\n", ""


def _ethtool(signals: NodeSignals, flag: str, dev: str) -> Answer:
    if dev not in signals.ports.values():
        return 71, "", f"Cannot get driver information: No such device ({dev})\n"
    if flag == "-i":
        info = {
            "driver": "mlx5_core",
            "version": "6.17.0-1021-nvidia",
            "firmware-version": "28.45.1020 (NVD0000000033)",
            "bus-info": "0000:01:00.0",
        } | signals.ethtool_driver.get(dev, {})
        return _OK, "".join(f"{k}: {v}\n" for k, v in info.items()), ""
    stats = {"rx_packets": 1_000_000, "tx_packets": 1_000_000, "rx_crc_errors_phy": 0}
    stats |= signals.ethtool_stats.get(dev, {})
    body = "".join(f"     {k}: {v}\n" for k, v in stats.items())
    return _OK, "NIC statistics:\n" + body, ""


def net_mtu(node: "SimulatedNode", netdev: str) -> int:
    """A fabric netdev's MTU: the node's own sysfs file when ``netplan apply``
    wrote one, else what the injectors set, else the unconfigured 1500."""
    sysfs = node.path(f"/sys/class/net/{netdev}/mtu", "root")
    if sysfs.exists():
        return int(sysfs.read_text().strip())
    return node.mtus.get(netdev, 1500)


def _egress_mtu(node: "SimulatedNode", target: str) -> int | None:
    """The MTU of the port whose /24 holds ``target``; with none, the smallest
    fabric port's (the kernel would pick a route we do not model)."""
    from ipaddress import IPv4Address, IPv4Interface

    try:
        address = IPv4Address(target)
    except ValueError:
        address = None
    ports = node.signals.ports.values()
    for netdev in ports:
        for cidr in filter(None, node.addresses.get(netdev, "").split(",")):
            if address and address in IPv4Interface(cidr).network:
                return net_mtu(node, netdev)
    mtus = [net_mtu(node, n) for n in ports]
    return min(mtus) if mtus else None


def _ping(node: "SimulatedNode", args: list[str]) -> Answer | None:
    """``ping -c 3 -W 2 -w 6 -M do -s N <addr>``, the MTU-clean form the peer check
    sends: refused when a local fabric port cannot carry ``N`` plus headers,
    otherwise answered by whether the address is a peer of this node."""
    if "-M" not in args or "do" not in args:
        return None  # the fabric apply's own ping is the session's
    size = int(args[args.index("-s") + 1]) if "-s" in args else 56
    mtu = _egress_mtu(node, args[-1])
    if mtu is not None and mtu < size + 28:
        return 2, "", f"ping: local error: message too long, mtu={mtu}\n"
    if args[-1] in node.fabric_peers:
        return _OK, "1 packets transmitted, 1 received, 0% packet loss\n", ""
    return 1, "", f"From {args[-1]}: Destination Host Unreachable\n"


def _cat(node: "SimulatedNode", signals: NodeSignals, target: str) -> Answer | None:
    static = {
        "/proc/meminfo": signals.meminfo,
        "/proc/swaps": signals.proc_swaps,
        "/proc/vmstat": signals.vmstat,
        "/proc/uptime": lambda: (
            f"{signals.uptime_seconds}.00 {signals.uptime_seconds}.00\n"
        ),
    }
    if target in static:
        return _OK, static[target](), ""
    if target in ("/var/run/cdi/nvidia.yaml", "/etc/cdi/nvidia.yaml"):
        return cdi_spec(signals, target)
    if m := _NET_MTU.match(target):
        if m.group(1) not in signals.ports.values():
            return None
        return _OK, f"{net_mtu(node, m.group(1))}\n", ""
    if m := _IB.match(target):
        return _infiniband(signals, m.group(1), m.group(2))
    if m := _NVME.match(target):
        return _nvme(signals, m.group(1), m.group(2))
    return None


def cdi_spec(signals: NodeSignals, target: str) -> Answer | None:
    """The CDI spec ``nvidia-ctk cdi generate`` wrote, as far as the doctor
    reads it: the driver library the spec mounts names its version."""
    if not signals.cdi_spec_present or target != "/var/run/cdi/nvidia.yaml":
        return None
    version = signals.cdi_driver_version or signals.driver_version
    return (
        _OK,
        "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\ncontainerEdits:\n  mounts:\n"
        f"  - hostPath: /usr/lib/x86_64-linux-gnu/libcuda.so.{version}\n",
        "",
    )


def _infiniband(signals: NodeSignals, dev: str, leaf: str) -> Answer | None:
    if dev not in signals.ports:
        return 1, "", f"cat: /sys/class/infiniband/{dev}: No such file or directory\n"
    if leaf == "state":
        return _OK, signals.port_state.get(dev, "4: ACTIVE") + "\n", ""
    if leaf == "phys_state":
        down = signals.port_state.get(dev, "4").startswith(("1", "2"))
        return _OK, ("3: Disabled\n" if down else "5: LinkUp\n"), ""
    if leaf == "rate":
        return _OK, signals.port_rate.get(dev, "200 Gb/sec (2X NDR)") + "\n", ""
    for folder, table in (
        ("counters", signals.ib_counters),
        ("hw_counters", signals.ib_hw_counters),
    ):
        if leaf.startswith(folder + "/"):
            name = leaf.split("/", 1)[1]
            return _OK, f"{table.get(dev, {}).get(name, 0)}\n", ""
    return None


def _nvme(signals: NodeSignals, name: str, leaf: str) -> Answer | None:
    drive = signals.nvme.get(name)
    if drive is None:
        return 1, "", f"cat: /sys/class/nvme/{name}: No such file or directory\n"
    table = {
        "model": f"{drive.model}\n",
        "firmware_rev": f"{drive.firmware_rev}\n",
        "state": f"{drive.state}\n",
        "temp1_input": f"{int(drive.temp_c * 1000)}\n",
        "temp1_crit": f"{int(drive.crit_c * 1000)}\n",
        "temp1_alarm": f"{drive.alarm}\n",
    }
    return (_OK, table[leaf], "") if leaf in table else None


# -- The injectors ---------------------------------------------------------


class FaultInjectors:
    """Mixed into :class:`SimulatedNode`: one method per fault, named for it.

    Every injector changes the answers it names and returns the node.
    """

    signals: NodeSignals
    mtus: dict[str, int]
    docker_journal_denied: bool

    def _port(self, dev: str | None) -> str:
        """An RDMA device by name, defaulting to the first port."""
        return dev or next(iter(self.signals.ports))

    def _netdev(self, dev: str | None) -> str:
        ports = self.signals.ports
        return ports.get(self._port(dev), dev or "")

    def with_kernel(self, release: str):
        self.signals.kernel_release = release
        return self

    def with_cmdline(self, extra: str):
        """Append to ``/proc/cmdline`` (``kho=off``, ``psi=0``, ...)."""
        node: "SimulatedNode" = self  # type: ignore[assignment]
        path = node.path("/proc/cmdline", "root")
        path.parent.mkdir(parents=True, exist_ok=True)
        current = path.read_text().strip() if path.exists() else DEFAULT_CMDLINE
        path.write_text(f"{current} {extra}\n")
        return self

    def with_unreadable_cmdline(self):
        self.signals.cmdline_unreadable = True
        return self

    def with_kho_cma_signature(self, free_gib: int = 9):
        """What the 7.0.0-1019 regression reads as in ``/proc/meminfo``:
        ``CmaTotal: 0 kB`` beside gigabytes of ``CmaFree`` (#267)."""
        self.signals.cma_reported = True
        self.signals.cma_total_kb = 0
        self.signals.cma_free_kb = free_gib * 1024 * 1024
        return self

    def with_update_grub_failing(self, message: str = "grub-mkconfig: no space left"):
        self.signals.update_grub_error = message
        return self

    def with_kho_snippet(self):
        """The GRUB drop-in the helper's ``SetKernelCmdlineSnippet`` writes,
        present on disk while ``/proc/cmdline`` still lacks the word (a
        reboot is what makes the running kernel carry it)."""
        node: "SimulatedNode" = self  # type: ignore[assignment]
        path = node.path(KHO_SNIPPET_PATH, "root")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(KHO_SNIPPET_TEXT)
        return self

    def with_cma_signature(self):
        """The kernel 7.0 CMA exhaustion: free CMA gone, the allocator
        complaining in the kernel journal."""
        self.signals.cma_free_kb = 0
        self.signals.journal += [
            JournalLine(
                "cma: cma_alloc: reserved: alloc failed, req-size: 512 pages, ret: -12",
                3,
            ),
            JournalLine(
                "mlx5_core 0000:01:00.0: mlx5_cmd_check:841:(pid 4242): "
                "REG_MR failed, status bad resource (0x5)",
                3,
            ),
        ]
        return self

    def with_xid(self, code: int, count: int = 1):
        self.signals.journal += [
            JournalLine(
                f"NVRM: Xid (PCI:0000:0f:00): {code}, pid={4000 + i}, "
                "name=python, channel 0x00000001",
                3,
            )
            for i in range(count)
        ]
        return self

    def with_journal_line(self, line: str, priority: int = 6):
        self.signals.journal.append(JournalLine(line, priority))
        return self

    def with_journal_unreadable(self):
        """The login user has neither ``adm`` nor ``systemd-journal``: both the
        kernel journal and ``-u docker`` are refused."""
        self.docker_journal_denied = True  # type: ignore[attr-defined]
        return self

    def with_driver(self, version: str):
        self.signals.driver_version = version
        return self

    def with_persistence(self, enabled: bool):
        self.signals.persistence = enabled
        return self

    def with_toolkit(self, version: str):
        self.signals.ctk_version = version
        return self

    def with_cdi_driver(self, version: str):
        """The CDI spec was generated for another driver than the loaded one."""
        self.signals.cdi_driver_version = version
        return self

    def with_persistence_daemon_off(self):
        """The persistence daemon, once started, leaves the mode disabled."""
        self.signals.daemon_sets_persistence = False
        return self

    def with_persistence_not_reported(self):
        self.signals.persistence = None
        return self

    def with_cdi(self, specs: list[str]):
        self.signals.cdi_specs = list(specs)
        return self

    def with_clock_unsynced(self):
        self.signals.ntp_synchronized = False
        return self

    def with_ntp_off(self):
        """The node's time service is switched off, so it is not synchronised."""
        self.signals.ntp_enabled = False
        self.signals.ntp_synchronized = False
        return self

    def with_other_time_service(self, name: str = "chrony"):
        self.signals.other_time_service = name
        return self

    def with_time_service_age(self, seconds: int):
        self.signals.time_service_age = seconds
        return self

    def with_model_disk_free(self, free_bytes: int):
        self.signals.model_disk_free = free_bytes
        return self

    def with_engine_root_free(self, free_bytes: int):
        self.signals.engine_root_free = free_bytes
        return self

    def with_inodes_free(self, count: int):
        self.signals.inodes_free = count
        return self

    def with_port_down(self, dev: str | None = None):
        self.signals.port_state[self._port(dev)] = "1: DOWN"
        return self

    def with_link_rate(self, rate: str, dev: str | None = None):
        self.signals.port_rate[self._port(dev)] = rate
        return self

    def _write_mtu(self, netdev: str, mtu: int) -> None:
        node: "SimulatedNode" = self  # type: ignore[assignment]
        sysfs = node.path(f"/sys/class/net/{netdev}/mtu", "root")
        sysfs.parent.mkdir(parents=True, exist_ok=True)
        sysfs.write_text(f"{mtu}\n")
        self.mtus[netdev] = mtu

    def with_fabric_mtu(self, mtu: int = 9000):
        """Every fabric port configured, as after a verified ``netplan apply``
        (an unconfigured port is 1500)."""
        for netdev in self.signals.ports.values():
            self._write_mtu(netdev, mtu)
        return self

    def with_mtu_mismatch(self, mtu: int = 1500, dev: str | None = None):
        """Every port at 9000 but one left at ``mtu``."""
        self.with_fabric_mtu()
        self._write_mtu(self._netdev(dev), mtu)
        return self

    def with_link_errors(self, counter: str, count: int, dev: str | None = None):
        """An ethtool statistic (``rx_crc_errors_phy``) at ``count``."""
        self.signals.ethtool_stats.setdefault(self._netdev(dev), {})[counter] = count
        return self

    def with_rdma_counter(
        self, name: str, count: int, dev: str | None = None, *, hw: bool = False
    ):
        """A ``counters/`` entry, or a ``hw_counters/`` one with ``hw=True``."""
        table = self.signals.ib_hw_counters if hw else self.signals.ib_counters
        table.setdefault(self._port(dev), {})[name] = count
        return self

    def with_swap(self, size_kb: int, used_kb: int, name: str = "/swap.img"):
        self.signals.swaps.append((name, size_kb, used_kb))
        return self

    def with_swap_activity(self, pswpin: int, pswpout: int):
        self.signals.pswpin, self.signals.pswpout = pswpin, pswpout
        return self

    def with_docker_storage(self, driver: str, root: str = "/var/lib/docker"):
        self.signals.docker_driver, self.signals.docker_root = driver, root
        return self

    def with_nvme(self, name: str = "nvme0", **fields):
        drive = self.signals.nvme.setdefault(name, NvmeState())
        for key, value in fields.items():
            setattr(drive, key, value)
        return self

    def with_nvme_hot(self, temp_c: float = 78.0, name: str = "nvme0"):
        return self.with_nvme(name, temp_c=temp_c)

    def with_nvme_failing(self, name: str = "nvme0"):
        return self.with_nvme(name, state="dead", alarm=1)

    def with_uptime(self, seconds: int):
        self.signals.uptime_seconds = seconds
        return self
