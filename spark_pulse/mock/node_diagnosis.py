"""What a simulated node's agent answers to ``Diagnose`` (#366).

The real agent takes each read from ``/proc``, ``/sys``, ``statvfs`` or one
direct ``exec``; the simulated node already models what such a machine says
(its units and lingering, its Docker daemon and journal, its ConnectX ports and
counters, the files a clean-up reads), so this module turns *that* model into
the same typed findings, with the same reading names the agent's
``agent/src/executor/checks/diagnose.rs`` uses. Simulation swaps the transport
and nothing else: the doctor's checks run unchanged over what comes back.

The commands named below (``systemctl is-active``, ``docker version``…) are the
shapes the simulated node's model is keyed by, not anything sent to a node.
"""

from __future__ import annotations

import re
import threading
import time
from typing import TYPE_CHECKING, Any

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import agent_render
from spark_pulse.agent import node_tuning
from spark_pulse.agent.bootstrap import SUDOERS_DROPINS
from spark_pulse.agent.checks import Finding
from spark_pulse.agent.diagnosis import DiagnoseRequest
from spark_pulse.mock import node_signals

if TYPE_CHECKING:  # pragma: no cover
    from spark_pulse.mock.bootstrap_node import SimulatedNode

#: Reads the agent skips in a ``light`` request, as ``diagnose.rs`` does.
FULL_ONLY = ("agent_privilege", "fabric_peers", "gpu_xid")

_PING = "ping -c 3 -W 2 -w 6 -M do -s 8972 {}"


def _first(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[0].strip() if lines else ""


def _reported(value: str) -> str:
    """``[N/A]`` is what a GPU that declines to report a field says: not
    reported, never zero."""
    word = value.strip()
    return "" if word.lower() in ("", "n/a", "[n/a]") else word


def _ok(check: str, readings: dict[str, Any], *, kind: str = "doctor") -> Finding:
    return Finding(check, kind, "ok", "read", "", readings)


def answer(request: pb.Diagnose, node: "SimulatedNode", user: str) -> pb.Diagnosis:
    """The typed answer to ``request``, from the node's own model."""
    asked = DiagnoseRequest.from_pb(request)
    reads = _Reads(node, user, asked)
    findings: list[Finding] = []
    for check in asked.checks:
        if asked.tier == "light" and check in FULL_ONLY:
            continue
        build = getattr(reads, check, None)
        if build is None:
            findings.append(Finding(check, "doctor", "unknown", "unknown_check"))
        else:
            findings.extend(build())
    return pb.Diagnosis(findings=[f.to_pb() for f in findings])


_SIMULATED: dict[str, "SimulatedNode"] = {}
#: The health sweep reads many nodes from a pool: two threads asking for the same
#: new address must get the one node, not each build their own.
_SIMULATED_LOCK = threading.Lock()
_SIMULATED_USER = "spark"


def simulated_node(address: str) -> "SimulatedNode":
    """The machine a simulated node's agent answers from: a healthy node built
    from the address's hardware profile, kept for the process so what a test or
    a dev server changes on it (``signals``) is what the next read says.

    The root directory is temporary and removed at exit; nothing here touches
    the real filesystem outside it.
    """
    with _SIMULATED_LOCK:
        return _simulated_node_locked(address)


def _simulated_node_locked(address: str) -> "SimulatedNode":
    import atexit
    import shutil
    import tempfile
    from pathlib import Path

    from spark_pulse.agent.bootstrap import LAUNCHD_LABEL
    from spark_pulse.agent.doctor_checks.node import UNIT
    from spark_pulse.mock import profiles
    from spark_pulse.mock.bootstrap_node import (
        SimulatedNode,
        SimulatedUser,
        SudoPolicy,
        UnitState,
    )

    node = _SIMULATED.get(address)
    if node is None:
        profile = profiles.profile_for(address)
        on_mac = profile.mac is not None
        root = Path(tempfile.mkdtemp(prefix="spark-sim-node-"))
        atexit.register(shutil.rmtree, root, True)
        node = SimulatedNode(
            address or "localhost",
            root,
            users={
                _SIMULATED_USER: SimulatedUser(
                    _SIMULATED_USER,
                    groups=("adm", "sudo", "docker"),
                    sudo=SudoPolicy(mode="password", password=None),
                )
            },
            docker_socket_users=set() if on_mac else {_SIMULATED_USER},
            linger={_SIMULATED_USER: True},
            system="Darwin" if on_mac else "Linux",
            profile=profile,
        )
        unit = LAUNCHD_LABEL if on_mac else UNIT
        node.units[unit] = UnitState(unit, enabled=True, active=True)
        # The addresses the simulated registry records for this node's fabric,
        # one per port in order, held by the ports the registry names.
        from spark_pulse.mock import node_registry

        held = node_registry._FABRIC.get(address, ())
        for (_dev, netdev), fabric_address in zip(
            sorted(node.signals.ports.items()), held
        ):
            node.addresses[netdev] = f"{fabric_address}/24"
        if held:
            # Addresses on the ports are what a verified apply leaves, and the
            # same apply sets the MTU: a node that holds one is not at 1500.
            node.with_fabric_mtu()
            # ...and the cable answers: the other nodes' fabric addresses are
            # its peers.
            node.fabric_peers.update(
                other
                for registered, addresses in node_registry._FABRIC.items()
                if registered != address
                for other in addresses
            )
        _SIMULATED[address] = node
    return node


def answer_for_address(request: pb.Diagnose, address: str) -> pb.Diagnosis:
    """What the simulated agent at ``address`` answers to ``request``."""
    return answer(request, simulated_node(address), _SIMULATED_USER)


class _Reads:
    def __init__(self, node: "SimulatedNode", user: str, request: DiagnoseRequest):
        self.node = node
        self.user = user
        self.request = request

    def _run(self, command: str) -> tuple[int, str]:
        from spark_pulse.mock.bootstrap_node import _probe_answer

        return _probe_answer(self.node, self.user, command)

    def _manager(self, scope: str, verb: str) -> tuple[int, str]:
        flag = "--user " if scope == "user" else ""
        return self._run(f"systemctl {flag}{verb} {self.request.unit}")

    # -- the agent's service ---------------------------------------------------

    def unit(self) -> list[Finding]:
        readings: dict[str, Any] = {}
        if self.node.system == "Darwin":
            job = "com.sparkpulse.agent"
            held = self.node.units.get(job)
            running = bool(held and held.active)
            return [_ok("unit", {"launchd_job": job, "launchd_running": running})]
        for scope in ("user", "system"):
            _, active = self._manager(scope, "is-active")
            code, enabled = self._manager(scope, "is-enabled")
            readings[f"{scope}_active"] = _first(active)
            readings[f"{scope}_enabled"] = _first(enabled)
            readings[f"{scope}_enabled_ok"] = code == 0
        return [_ok("unit", readings)]

    def linger(self) -> list[Finding]:
        _, user_active = self._manager("user", "is-active")
        _, system_active = self._manager("system", "is-active")
        code, text = self._run(f"loginctl show-user {self.user} -p Linger")
        return [
            _ok(
                "linger",
                {
                    "user_active": _first(user_active),
                    "system_active": _first(system_active),
                    "user": self.user,
                    "linger": text.strip().partition("=")[2].strip(),
                    "linger_ok": code == 0,
                    "linger_message": "" if code == 0 else _first(text),
                },
            )
        ]

    def docker_socket(self) -> list[Finding]:
        code, text = self._run("docker version --format '{{.Server.Version}}'")
        version_ok = code == 0 and bool(text.strip())
        problem = "" if code == 0 else text.strip()
        _, state = self._run("systemctl is-active docker")
        journal_ok, journal, journal_problem = False, "", ""
        if not version_ok and "cannot connect to the docker daemon" in problem.lower():
            jcode, jtext = self._run("journalctl -u docker --no-pager -n 20")
            journal_ok = jcode == 0
            journal = jtext.strip() if jcode == 0 else ""
            journal_problem = "" if jcode == 0 else jtext.strip()
        _, groups = self._run("id -nG")
        _, account = self._run(f"id -nG {self.user}")
        return [
            _ok(
                "docker_socket",
                {
                    "version_ok": version_ok,
                    "version": _first(text) if code == 0 else "",
                    "problem": problem,
                    "unit_state": _first(state) or "unknown",
                    "journal_ok": journal_ok,
                    "journal": journal,
                    "journal_problem": journal_problem,
                    "user": self.user,
                    "groups": groups.split(),
                    "account_groups": account.split(),
                    "account_groups_read": True,
                },
            )
        ]

    # -- the host --------------------------------------------------------------

    def agent_identity(self) -> list[Finding]:
        _, groups = self._run("id -nG")
        _, account = self._run(f"id -nG {self.user}")
        return [
            _ok(
                "agent_identity",
                {
                    "user": self.user,
                    "uid": 1000,
                    "groups": groups.split(),
                    "account_groups": account.split(),
                    "account_groups_read": True,
                },
            )
        ]

    def agent_disk(self) -> list[Finding]:
        free = (self.node.free_bytes // 1024) * 1024
        return [_ok("agent_disk", {"free_bytes": free, "path": "/"})]

    def clock(self) -> list[Finding]:
        now = time.time() + self.node.clock_skew
        return [
            _ok(
                "clock",
                {
                    "epoch_seconds": int(now),
                    "epoch_ms": int(now * 1000),
                    "handled_ms": 0,
                },
            )
        ]

    def mac(self) -> list[Finding]:
        from spark_pulse.mock import bootstrap_node, profiles

        if self.node.system != "Darwin":
            return [Finding("mac", "doctor", "unknown", "unmeasured", "", {})]
        mac = getattr(self.node.profile, "mac", None) or profiles.MAC_MINI_M6.mac
        return [
            _ok(
                "mac",
                {
                    "pressure_level": mac.pressure_level,
                    "available_percent": mac.available_percent,
                    "sleep_minutes": mac.sleep_minutes,
                    "boot_job": self.node.path(
                        bootstrap_node.BOOT_JOB, "root"
                    ).exists(),
                    "auto_login": mac.auto_login,
                },
            )
        ]

    def agent_privilege(self) -> list[Finding]:
        node, user = self.node, self.user
        names = [d.name for d in SUDOERS_DROPINS]
        account = node.users.get(user)
        base: dict[str, Any] = {
            "is_root": bool(account and account.uid == 0),
            "blocked": bool(node.no_new_privileges),
            "all": False,
            "dropins": names,
        }
        if node.no_new_privileges or account is None:
            return [_ok("agent_privilege", {**base, "missing": names})]
        written = {
            name
            for name in names
            if node.path(f"/etc/sudoers.d/spark-pulse-agent-{name}", "root").exists()
        }
        held = (
            set(names)
            if node.agent_dropins is None
            else set(node.agent_dropins) | written
        ) & set(names)
        # What the node's own sudo can take, as the agent's renderer says for it.
        unsupported: list[str] = []
        undetermined: list[str] = []
        sudo_version = node.sudo_version
        try:
            agent_render.sudoers("nmcli", user, sudo_version=sudo_version)
        except agent_render.NotWritable:
            (undetermined if not sudo_version.strip() else unsupported).append("nmcli")
        except agent_render.RenderFailed:  # pragma: no cover - no usable agent binary
            pass
        left = [
            n for n in names if n not in held and n not in unsupported + undetermined
        ]
        return [
            _ok(
                "agent_privilege",
                {
                    **base,
                    "missing": left,
                    "unsupported": unsupported,
                    "undetermined": undetermined,
                    "sudo_rs": sudo_version.lower().startswith("sudo-rs"),
                },
            )
        ]

    # -- the fabric ------------------------------------------------------------

    def fabric(self) -> list[Finding]:
        node = self.node
        signals = node.signals
        found = [_ok("fabric", {})]
        for dev, netdev in sorted(signals.ports.items()):
            state = signals.port_state.get(dev, "4: ACTIVE")
            down = state.startswith(("1", "2"))
            cidrs = [c for c in node.addresses.get(netdev, "").split(",") if c]
            found.append(
                Finding(
                    "fabric",
                    "port",
                    "ok",
                    "read",
                    dev,
                    {
                        "state": state,
                        "rate": signals.port_rate.get(dev, "200 Gb/sec (2X NDR)"),
                        "netdev": netdev,
                        "operstate": "down" if down else "up",
                        "mtu": node_signals.net_mtu(node, netdev),
                        "cidrs": cidrs,
                    },
                )
            )
        return found

    def fabric_counters(self) -> list[Finding]:
        signals = self.node.signals
        readings: dict[str, Any] = {}
        for dev in sorted(signals.ports):
            for leaf in self.request.counters:
                folder, _, name = leaf.partition("/")
                table = (
                    signals.ib_counters
                    if folder == "counters"
                    else signals.ib_hw_counters
                )
                readings[f"{dev}/1/{leaf}"] = float(table.get(dev, {}).get(name, 0))
        return [_ok("fabric_counters", readings)]

    def fabric_peers(self) -> list[Finding]:
        found = [_ok("fabric_peers", {})]
        for peer in self.request.peers[:4]:
            code, text = self._run(_PING.format(peer))
            found.append(
                Finding(
                    "fabric_peers",
                    "peer",
                    "ok",
                    "read",
                    peer,
                    {"code": code, "message": _first(text)[:200]},
                )
            )
        return found

    def versions(self) -> list[Finding]:
        node = self.node
        _, kernel = self._run("uname -r")
        _, driver = self._run(
            "nvidia-smi --query-gpu=driver_version --format=csv,noheader"
        )
        firmware = ""
        for _dev, netdev in sorted(node.signals.ports.items()):
            _, info = node_signals._ethtool(node.signals, "-i", netdev)[:2]
            for line in info.splitlines():
                if line.startswith("firmware-version: "):
                    firmware = line.split(": ", 1)[1].strip()
            break
        code, runtime = self._run("docker version --format '{{.Server.Version}}'")
        return [
            _ok(
                "versions",
                {
                    "kernel": _first(kernel),
                    "driver": _first(driver),
                    "firmware": firmware,
                    "runtime": _first(runtime) if code == 0 else "",
                },
            )
        ]

    def kernel(self) -> list[Finding]:
        """What ``diagnose.rs`` reads for ``kernel``: the release, the version
        line, the architecture, the CMA lines (absent on a kernel without a
        pool), the command line, the uptime and the KHO drop-in file."""
        node, signals = self.node, self.node.signals
        platform = getattr(node.profile, "platform", "")
        arch = {"linux/arm64": "aarch64", "linux/amd64": "x86_64"}.get(
            platform, node.machine
        )
        cmdline = node.path("/proc/cmdline", "root")
        snippet = node.path(node_signals.KHO_SNIPPET_PATH, "root")
        readable = not signals.cmdline_unreadable
        readings: dict[str, Any] = {
            "release": signals.kernel_release,
            "version": f"Linux version {signals.kernel_release} (buildd) #1 SMP",
            "arch": arch,
            "meminfo_read": True,
            "cmdline_read": readable,
            "kho_snippet_present": snippet.exists(),
            "kho_snippet": snippet.read_text() if snippet.exists() else "",
            "cmdline": (
                cmdline.read_text().split() if readable and cmdline.exists() else []
            ),
            "uptime_seconds": signals.uptime_seconds,
        }
        if signals.cma_reported:
            readings["cma_total_kb"] = signals.cma_total_kb
            readings["cma_free_kb"] = signals.cma_free_kb
        return [_ok("kernel", readings)]

    # -- the GPU stack ---------------------------------------------------------

    def gpu(self) -> list[Finding]:
        code, smi = self._run(
            "nvidia-smi --query-gpu=driver_version,name --format=csv,noheader"
        )
        driver, names = "", []
        if code == 0:
            for row in smi.splitlines():
                version, _, name = row.partition(",")
                driver = driver or _reported(version)
                if _reported(name) and _reported(name) not in names:
                    names.append(_reported(name))
        persistence = ""
        code, report = self._run(
            "nvidia-smi --query-gpu=persistence_mode --format=csv,noheader"
        )
        if code == 0:
            for word in (w.strip().lower() for w in report.splitlines()):
                if not word:
                    continue
                if word == "disabled":
                    persistence = "disabled"
                    break
                if word != "enabled":
                    persistence = "not_reported"
                elif not persistence:
                    persistence = "enabled"
        code, ctk = self._run("nvidia-ctk --version")
        ctk_version = ""
        if code == 0 and "version" in ctk:
            ctk_version = ctk.split("version", 1)[1].strip()
        cdi_specs = []
        spec = node_signals.cdi_spec(self.node.signals, "/var/run/cdi/nvidia.yaml")
        if spec is not None:
            found = re.search(r"libcuda\.so\.([0-9][0-9.]*[0-9])", spec[1])
            cdi_specs.append(
                f"/var/run/cdi/nvidia.yaml|{found.group(1) if found else ''}"
            )
        return [
            _ok(
                "gpu",
                {
                    "driver": driver,
                    "gpu_names": names,
                    "persistence": persistence,
                    "ctk_present": code != 127,
                    "ctk_version": ctk_version,
                    "cdi_specs": cdi_specs,
                },
            )
        ]

    def _boot_epoch(self) -> int:
        # The simulated clock, not this machine's: the journal's stamps are
        # NOW's, so a boot read from time.time() moves past them as the days go
        # by and every Xid reads as one from before the boot.
        boot = node_signals.NOW.timestamp()
        return int(boot) - self.node.signals.uptime_seconds

    def gpu_xid(self) -> list[Finding]:
        code, log = self._run(
            "journalctl -k -b --since=-24h -g 'NVRM: Xid' -o short-iso --no-pager"
        )
        if code != 0 or "insufficient permissions" in log.lower():
            return [
                _ok(
                    "gpu_xid",
                    {
                        "xid_read": False,
                        "xid_problem": _first(log),
                        "xid_events": [],
                        "xid_truncated": False,
                        "boot_epoch": self._boot_epoch(),
                    },
                )
            ]
        events = []
        for line in log.splitlines():
            found = re.search(r"NVRM: Xid[^)]*\): (\d+)", line)
            if found:
                events.append(f"{found.group(1)}|{line.split()[0]}")
        return [
            _ok(
                "gpu_xid",
                {
                    "xid_read": True,
                    "xid_problem": "",
                    "xid_events": events,
                    "xid_truncated": False,
                    "boot_epoch": self._boot_epoch(),
                },
            )
        ]

    # -- the host --------------------------------------------------------------

    def time_sync(self) -> list[Finding]:
        code, text = self._run("timedatectl show -p NTPSynchronized -p NTP")
        values = dict(
            line.partition("=")[::2] for line in text.splitlines() if "=" in line
        )
        synchronized = values.get("NTPSynchronized", "").strip()
        signals = self.node.signals
        readings: dict[str, Any] = {
            "read": code == 0 and synchronized in ("yes", "no"),
            "problem": "" if code == 0 else _first(text),
            "synchronized": synchronized,
            "ntp": values.get("NTP", "").strip(),
            "uptime_seconds": signals.uptime_seconds,
            "other_service": signals.other_time_service or "",
        }
        if signals.ntp_enabled:
            age = signals.time_service_age
            readings["service_age_seconds"] = (
                min(age, signals.uptime_seconds)
                if age is not None
                else signals.uptime_seconds
            )
        return [_ok("time_sync", readings)]

    def storage(self) -> list[Finding]:
        signals = self.node.signals
        podman = signals.container_runtime == "podman"
        code, text = self._run(
            "podman info --format '{{.Store.GraphDriverName}} {{.Store.GraphRoot}}'"
            if podman
            else "docker info --format '{{.Driver}} {{.DockerRootDir}}'"
        )
        driver, _, root = text.strip().partition(" ")
        if self.node.system == "Darwin":
            code, text = 1, "neither docker nor podman is installed"
        read = code == 0 and bool(driver)
        found = [
            _ok(
                "storage",
                {
                    "runtime": "podman" if podman else "docker",
                    "driver": driver if read else "",
                    "root": root.strip() if read else "",
                    "driver_read": read,
                    "problem": "" if read else _first(text),
                },
            )
        ]
        total = 4 * 1024**4
        inodes = signals.inodes_free if signals.inodes_free is not None else 200_000_000
        places = []
        if self.request.model_dir:
            places.append(
                (
                    "hf-cache",
                    signals.model_disk_free,
                    self.request.model_dir.replace("~", "/home/" + self.user, 1),
                )
            )
        if read and root.strip().startswith("/"):
            places.append(("engine-root", signals.engine_root_free, root.strip()))
        for subject, free, path in places:
            free = free if free is not None else (self.node.free_bytes // 1024) * 1024
            found.append(
                Finding(
                    "storage",
                    "fs",
                    "ok",
                    "read",
                    subject,
                    {
                        "path": path,
                        "exact": True,
                        "free_bytes": free,
                        "total_bytes": total,
                        "free_inodes": inodes,
                        "total_inodes": 244_000_000,
                    },
                )
            )
        return found

    def swap(self) -> list[Finding]:
        _, swaps = self._run("cat /proc/swaps")
        _, vmstat = self._run("cat /proc/vmstat")
        areas = []
        for line in swaps.splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 4:
                areas.append((fields[0], int(fields[2]), int(fields[3])))
        counters = {}
        for line in vmstat.splitlines():
            name, _, number = line.partition(" ")
            if name in ("pswpin", "pswpout") and number.strip().isdigit():
                counters[name] = int(number)
        readings: dict[str, Any] = {
            "swaps_read": bool(swaps.strip()),
            "counters_read": len(counters) == 2,
            "total_kb": sum(a[1] for a in areas),
            "used_kb": sum(a[2] for a in areas),
            "areas": [f"{n}|{s}|{u}" for n, s, u in areas],
        }
        if len(counters) == 2:
            readings.update(counters)
        knob = self.node.path("/proc/sys/vm/swappiness", "root")
        if knob.exists():
            readings["swappiness"] = int(knob.read_text())
        return [_ok("swap", readings)]

    def nvme(self) -> list[Finding]:
        code, names = self._run("ls /sys/class/nvme")
        listed = [n for n in names.split() if n.startswith("nvme")]
        found = [_ok("nvme", {"present": bool(listed), "listed": code == 0})]
        for name in listed:
            base = f"/sys/class/nvme/{name}"

            def cat(leaf: str, base: str = base) -> str:
                got, body = self._run(f"cat {base}/{leaf}")
                return body.strip() if got == 0 else ""

            state = cat("state")
            readings: dict[str, Any] = {
                "model": cat("model"),
                "firmware_rev": cat("firmware_rev"),
                "state_read": bool(state),
                "state": state,
            }
            for leaf, key in (("temp1_input", "temp_c"), ("temp1_crit", "crit_c")):
                number = cat(f"hwmon0/{leaf}")
                if number.lstrip("-").isdigit():
                    readings[key] = int(number) / 1000.0
            alarm = cat("hwmon0/temp1_alarm")
            if alarm.isdigit():
                readings["alarm"] = int(alarm)
            found.append(Finding("nvme", "controller", "ok", "read", name, readings))
        return found

    # -- the caches and the clean-ups ------------------------------------------

    def engine_caches(self) -> list[Finding]:
        from spark_pulse.mock.bootstrap_node import _foreign_under

        found = [_ok("engine_caches", {"user": self.user})]
        for directory in self.request.cache_dirs:
            count = (
                _foreign_under(self.node, self.user, directory)
                if self.node.path(directory, self.user).is_dir()
                else 0
            )
            found.append(
                Finding(
                    "engine_caches", "dir", "ok", "read", directory, {"count": count}
                )
            )
        return found

    def tunings(self) -> list[Finding]:
        from spark_pulse.mock.bootstrap_node import _show_text

        node = self.node
        found = [_ok("tunings", {})]
        properties = [
            "Id",
            "LoadState",
            "UnitFileState",
            "ActiveState",
            "MemoryCurrent",
        ]
        for tuning_id, units, also in self.request.tunings:
            summary: dict[str, Any] = {}
            if units:
                shown = (
                    node_tuning.parse_show(_show_text(node, units, properties))
                    if node.system_manager
                    else {}
                )
                summary["units_read"] = bool(shown)
                for unit in shown.values():
                    row: dict[str, Any] = {
                        "name": unit.name,
                        "load_state": unit.load_state,
                        "file_state": unit.file_state,
                        "active_state": unit.active_state,
                    }
                    if unit.memory_bytes is not None:
                        row["memory_bytes"] = unit.memory_bytes
                    found.append(
                        Finding("tunings", "unit", "ok", "read", tuning_id, row)
                    )
            if "default_target" in also:
                summary["default_target"] = node.default_target
            if "watermark" in also:
                knob = node.path("/proc/sys/vm/watermark_boost_factor", "root")
                summary["watermark"] = knob.read_text().strip() if knob.exists() else ""
            if "swappiness" in also:
                knob = node.path("/proc/sys/vm/swappiness", "root")
                summary["swappiness"] = (
                    knob.read_text().strip() if knob.exists() else ""
                )
            if "cmdline" in also:
                cmdline = node.path("/proc/cmdline", "root")
                summary["cmdline"] = (
                    cmdline.read_text().split() if cmdline.exists() else []
                )
            if "snaps" in also:
                summary["snaps_read"] = node.snaps is not None
                summary["snaps"] = list(node.snaps or [])
            found.append(
                Finding("tunings", "summary", "ok", "read", tuning_id, summary)
            )
        return found
