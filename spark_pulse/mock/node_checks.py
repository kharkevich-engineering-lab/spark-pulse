"""The simulated node's answer to ``CheckNode`` (#364, #365).

Simulation has no agent, so there is nothing to run the Rust readers on: this is
the part that is *invented*, and it is invented as a machine, not as findings.
A :class:`SimHost` is what a node would read — the GPU rows ``nvidia-smi``
prints, ``/proc/meminfo``, the listening sockets, the devices under ``/sys``,
Docker's ``info`` or Podman's CDI directory — and :func:`answer` judges it the
way ``agent/src/executor/checks`` does, so everything the control plane does
with the reply (the wording, the verdicts, the memory budget) is the real code.
The reason codes and readings are the wire's; ``tests/test_simulated_checks.py``
holds the two profiles' answers to what the agent's own tests pin.

What is *not* mirrored here is anything about how the agent reads: that is
Rust's, with fixture trees of its own.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from spark_pulse.agent import checks as nc
from spark_pulse.mock import profiles
from spark_pulse.tools import memory_shape

GiB = 1024**3

#: A stock DGX Spark's Docker: no ``nvidia`` runtime registered, the toolkit's
#: hook present (which is the path ``--gpus all`` takes).
SIM_DOCKER_VERSION = "27.5.1"
SIM_DOCKER_ROOT = "/var/lib/docker"
SIM_RUNTIMES = ("io.containerd.runc.v2", "runc")
SIM_LISTENING_PORTS = (22, 5000, 8100)
SIM_NETDEVS = ("lo", "eth0", "docker0", "enp1s0f0np0", "enp1s0f1np1")
#: ``/sys/class/infiniband`` on a Spark lists every RoCE device, twins
#: included, whether or not its link is up.
SIM_IBDEVS = (
    "ib0",
    "ib1",
    "rocep1s0f0",
    "rocep1s0f1",
    "roceP2p1s0f0",
    "roceP2p1s0f1",
)
#: ``ibdev2netdev`` on a Spark with one cable in the outermost QSFP port —
#: the exact four lines ``spark-vllm-docker`` ``docs/NETWORKING.md`` prints at
#: lines 22-27. Two ports up, so this simulates the non-mesh shape.
SIM_IBDEV2NETDEV = (
    "rocep1s0f0 port 1 ==> enp1s0f0np0 (Down)\n"
    "rocep1s0f1 port 1 ==> enp1s0f1np1 (Up)\n"
    "roceP2p1s0f0 port 1 ==> enP2p1s0f0np0 (Down)\n"
    "roceP2p1s0f1 port 1 ==> enP2p1s0f1np1 (Up)"
)

#: The addresses NETWORKING.md's netplan profile gives those twins (lines
#: 95-112). The two twins are deliberately on different subnets, which is the
#: rule the guide states in bold at line 133.
SIM_IP_ADDRESSES = (
    "1: lo    inet 127.0.0.1/8 scope host lo\n"
    "2: eth0    inet 192.168.1.100/24 brd 192.168.1.255 scope global eth0\n"
    "3: enp1s0f1np1    inet 192.168.177.11/24 scope global enp1s0f1np1\n"
    "4: enP2p1s0f1np1    inet 192.168.178.11/24 scope global enP2p1s0f1np1"
)
SIM_MEM_TOTAL_KB = 126_950_000
SIM_MEM_AVAILABLE_KB = 101_400_000
SIM_DISK_TOTAL_KB = 3_800_000_000
SIM_DISK_FREE_KB = 1_900_000_000


@dataclass
class SimHost:
    """What a simulated node's files, sockets and daemon say."""

    runtime: str = "docker"  # docker | podman | unknown
    docker_version: str = SIM_DOCKER_VERSION
    docker_root: str = SIM_DOCKER_ROOT
    #: ``None`` is a daemon that would not answer ``info``.
    docker_runtimes: tuple[str, ...] | None = SIM_RUNTIMES
    hook: bool = True
    cdi_specs: tuple[str, ...] = ()
    podman_version: str = ""
    rootless: bool = False
    cdi_devices: tuple[str, ...] = ()
    store_root: str = ""
    #: ``systemctl --user is-enabled podman.socket``'s word; ``None`` unasked.
    socket_state: str | None = "enabled"
    subuid_missing: tuple[str, ...] = ()
    sockets: tuple[str, ...] = ()
    #: ``nvidia-smi`` rows; an empty list with ``gpu_error`` is a failed call.
    gpus: tuple[nc.Gpu, ...] = ()
    gpu_error: str = ""
    mem_total_bytes: int | None = SIM_MEM_TOTAL_KB * 1024
    mem_available_bytes: int | None = SIM_MEM_AVAILABLE_KB * 1024
    #: ``None`` is a node whose listening sockets cannot be read.
    listening: tuple[int, ...] | None = SIM_LISTENING_PORTS
    netdevs: tuple[str, ...] | None = SIM_NETDEVS
    ibdevs: tuple[str, ...] = SIM_IBDEVS
    page_size: int = 4096
    buddyinfo: str = ""
    #: ``None`` is a filesystem that cannot be measured.
    disk_total_bytes: int | None = SIM_DISK_TOTAL_KB * 1024
    disk_free_bytes: int = SIM_DISK_FREE_KB * 1024
    mount: str = "/"
    #: What the node's agent reported of its fabric on its heartbeat, in the
    #: form ``discovery.fabric_from_output`` reads; ``None`` is an agent that
    #: reports no RoCE ports.
    fabric_output: str | None = SIM_IBDEV2NETDEV + "\n== addr\n" + SIM_IP_ADDRESSES
    extra: dict[str, Any] = field(default_factory=dict)


def host_for(profile: profiles.NodeProfile) -> SimHost:
    """The host a profile describes: this hardware, not a convenient fiction."""
    discrete = profile.gpu_memory_total_bytes is not None
    if profile is profiles.SPARK or not discrete:
        gpu = nc.Gpu(0, profile.gpu_name)
    else:
        # The simulated card has always answered its *used* memory in the
        # column the pre-flight reads as free (``nvidia_smi_row``); the pinned
        # parity with today's output keeps it.
        gpu = nc.Gpu(
            0,
            profile.gpu_name,
            profile.gpu_memory_total_bytes // (1024**2),
            (profile.gpu_memory_used_bytes or 0) // (1024**2),
        )
    host = SimHost(
        gpus=(gpu,),
        page_size=profile.page_size_bytes,
        buddyinfo=profile.buddyinfo,
    )
    if profile is not profiles.SPARK:
        host.mem_total_bytes = profile.memory_total_bytes
        host.mem_available_bytes = profile.memory_available_bytes
    if profile.platform.startswith("darwin/"):
        host.runtime = "unknown"
        host.netdevs, host.ibdevs, host.fabric_output = (), (), None
    if profile.container_runtime == "podman":
        host.runtime = "podman"
        host.podman_version = profile.runtime_version
        host.rootless = profile.rootless
        host.cdi_devices = tuple(profile.cdi_devices)
        host.store_root = profile.store_root
    return host


def answer(request: nc.CheckRequest, host: SimHost) -> nc.NodeChecks:
    """Judge ``host`` as the agent would."""
    reply = nc.NodeChecks()
    if request.wants(nc.RUNTIME):
        reply.findings.extend(_runtime(host))
    reply.runtime = host.runtime if request.wants(nc.RUNTIME) else ""
    reply.storage_root = _storage_root(host)

    reports_gpu_memory = any(g.memory_free_mib is not None for g in host.gpus)
    if request.wants(nc.GPU) or request.wants(nc.MEMORY):
        reply.mem_total_bytes = host.mem_total_bytes
        reply.mem_available_bytes = host.mem_available_bytes
    if request.wants(nc.GPU):
        reply.gpus = list(host.gpus)
        reply.findings.append(_gpu(host))
    if request.wants(nc.PORTS):
        reply.listening_read = host.listening is not None
        reply.listening = sorted(host.listening or ())
        reply.findings.extend(_ports(request, host))
    if request.wants(nc.INTERFACES) and (request.netdevs or request.ibdevs):
        reply.findings.extend(_interfaces(request, host))
    if request.wants(nc.FABRIC) and host.fabric_output is not None:
        reply.roce_links, reply.interfaces = _fabric_messages(host)
    if request.wants(nc.DISK):
        reply.findings.extend(_disk(request, host, reply.storage_root))
    if request.wants(nc.MEMORY_SHAPE) and not reports_gpu_memory:
        finding = _shape(request, host)
        if finding is not None:
            reply.findings.append(finding)
    return reply


def _f(
    check: str,
    kind: str,
    status: str,
    reason: str,
    subject: str = "",
    **readings: Any,
) -> nc.Finding:
    return nc.Finding(check, kind, status, reason, subject, readings)


# ── The runtime ──────────────────────────────────────────────────────────────


def _storage_root(host: SimHost) -> str:
    if host.runtime == "docker":
        return host.docker_root or SIM_DOCKER_ROOT
    if host.runtime == "podman":
        return host.store_root
    return ""


def _runtime(host: SimHost) -> list[nc.Finding]:
    if host.runtime == "docker":
        daemon = _f(
            "docker-daemon",
            "daemon",
            nc.STATUS_OK,
            "docker.responding",
            version=host.docker_version,
            root=_storage_root(host),
        )
        if host.docker_runtimes is None:
            gpu = _f(
                "gpu-access",
                "gpu",
                nc.STATUS_BROKEN,
                "gpu_access.runtimes_unreadable",
            )
            return [daemon, gpu]
        runtimes = list(host.docker_runtimes)
        named = next((n for n in runtimes if "nvidia" in n), "")
        base = {
            "runtimes": runtimes,
            "hook": host.hook,
            "cdi_specs": list(host.cdi_specs),
        }
        if host.hook:
            extra = {"runtime": named} if named else {}
            gpu = _f(
                "gpu-access", "gpu", nc.STATUS_OK, "gpu_access.hook", **base, **extra
            )
        elif named:
            gpu = _f("gpu-access", "gpu", nc.STATUS_OK, "gpu_access.runtime", **base)
        elif host.cdi_specs:
            gpu = _f("gpu-access", "gpu", nc.STATUS_OK, "gpu_access.cdi", **base)
        else:
            gpu = _f("gpu-access", "gpu", nc.STATUS_BROKEN, "gpu_access.none", **base)
        return [daemon, gpu]
    if host.runtime == "podman":
        findings = [
            _f(
                "podman-daemon",
                "daemon",
                nc.STATUS_OK,
                "podman.responding",
                version=host.podman_version,
                rootless=host.rootless,
                root=host.store_root,
            )
        ]
        gpus = [d for d in host.cdi_devices if d.startswith("nvidia.com/gpu=")]
        if gpus:
            chosen = "nvidia.com/gpu=all" if "nvidia.com/gpu=all" in gpus else gpus[0]
            findings.append(
                _f(
                    "gpu-access",
                    "gpu",
                    nc.STATUS_OK,
                    "gpu_access.podman_cdi",
                    chosen=chosen,
                    cdi_devices=list(host.cdi_devices),
                )
            )
        else:
            findings.append(
                _f(
                    "gpu-access",
                    "gpu",
                    nc.STATUS_BROKEN,
                    "gpu_access.podman_no_cdi",
                    cdi_devices=list(host.cdi_devices),
                )
            )
        if host.rootless:
            if host.socket_state is None:
                findings.append(
                    _f(
                        "podman-socket",
                        "host",
                        nc.STATUS_UNKNOWN,
                        "podman_socket.unasked",
                    )
                )
            elif host.socket_state == "enabled":
                findings.append(
                    _f(
                        "podman-socket",
                        "host",
                        nc.STATUS_OK,
                        "podman_socket.enabled",
                        state="enabled",
                    )
                )
            else:
                findings.append(
                    _f(
                        "podman-socket",
                        "host",
                        nc.STATUS_WARN,
                        "podman_socket.not_enabled",
                        state=host.socket_state,
                    )
                )
            if host.subuid_missing:
                findings.append(
                    _f(
                        "subuid",
                        "host",
                        nc.STATUS_BROKEN,
                        "subuid.missing",
                        files=list(host.subuid_missing),
                    )
                )
            else:
                findings.append(_f("subuid", "host", nc.STATUS_OK, "subuid.ok"))
        return findings
    return [
        _f(
            "container-runtime",
            "daemon",
            nc.STATUS_BROKEN,
            "runtime.none",
            sockets=list(host.sockets),
        ),
        _f("gpu-access", "gpu", nc.STATUS_BROKEN, "gpu_access.unknown_runtime"),
    ]


# ── The machine ──────────────────────────────────────────────────────────────


def _gpu(host: SimHost) -> nc.Finding:
    if host.gpu_error or not host.gpus:
        return _f(
            "gpu",
            "gpu",
            nc.STATUS_BROKEN,
            "gpu.none",
            message=host.gpu_error,
        )
    reported = [g for g in host.gpus if g.memory_free_mib is not None]
    if reported:
        free_mib = sum(int(g.memory_free_mib or 0) for g in reported)
        return _f(
            "gpu",
            "gpu",
            nc.STATUS_OK,
            "gpu.reported",
            gpu_count=len(host.gpus),
            free_bytes=free_mib * 1024 * 1024,
            memory_source="nvidia-smi",
        )
    if host.mem_available_bytes:
        return _f(
            "gpu",
            "gpu",
            nc.STATUS_OK,
            "gpu.unified",
            gpu_count=len(host.gpus),
            free_bytes=int(host.mem_available_bytes),
            memory_source="meminfo",
        )
    return _f(
        "gpu",
        "gpu",
        nc.STATUS_WARN,
        "gpu.unreported",
        gpu_count=len(host.gpus),
        memory_source="unavailable",
    )


def _ports(request: nc.CheckRequest, host: SimHost) -> list[nc.Finding]:
    if host.listening is None:
        api = next((p for p, role, _ in request.ports if role == "api"), 0)
        return [_f("ports", "ports", nc.STATUS_WARN, "ports.unreadable", api_port=api)]
    findings = []
    for port, role, fatal in request.ports:
        if not port:
            continue
        busy = port in host.listening
        if not busy:
            status, reason = nc.STATUS_OK, "ports.free"
        elif fatal:
            status, reason = nc.STATUS_BROKEN, "ports.bound"
        else:
            status, reason = nc.STATUS_WARN, "ports.bound_nonfatal"
        findings.append(
            _f("ports", "ports", status, reason, str(port), port=port, role=role)
        )
    return findings


def _resolves(name: str, devices: set[str]) -> bool:
    return name in devices or any(d.startswith(name) for d in devices)


def _interfaces(request: nc.CheckRequest, host: SimHost) -> list[nc.Finding]:
    if host.netdevs is None:
        return [_f("interfaces", "interfaces", nc.STATUS_WARN, "interfaces.unreadable")]
    net, ib = set(host.netdevs), set(host.ibdevs)
    everything = sorted(net | ib)
    findings = []
    rows = [
        (n, _resolves(n, net), "/sys/class/net") for n in sorted(set(request.netdevs))
    ] + [
        (n, _resolves(n, ib), "/sys/class/infiniband")
        for n in sorted(set(request.ibdevs))
    ]
    for name, present, where in rows:
        if present:
            findings.append(
                _f(
                    "interfaces",
                    "interfaces",
                    nc.STATUS_OK,
                    "interface.present",
                    name,
                    interface=name,
                )
            )
        else:
            findings.append(
                _f(
                    "interfaces",
                    "interfaces",
                    nc.STATUS_BROKEN,
                    "interface.missing",
                    name,
                    interface=name,
                    where=where,
                    present=everything,
                )
            )
    return findings


def _fabric_messages(host: SimHost) -> tuple[list[Any], list[Any]]:
    """``ibdev2netdev`` and ``ip addr`` as the heartbeat's typed messages."""
    from spark_pulse.agent import agent_pb2 as pb

    ibdev, _, addrs = (host.fabric_output or "").partition("\n== addr\n")
    links = []
    for line in ibdev.splitlines():
        parts = line.split()
        if len(parts) >= 5:
            links.append(
                pb.RoceLink(
                    hca=parts[0],
                    netdev=parts[4],
                    is_up="(Up)" in line,
                )
            )
    interfaces = []
    for line in addrs.splitlines():
        parts = line.split()
        if "inet" in parts:
            name = parts[1].rstrip(":")
            ip, _, prefix = parts[parts.index("inet") + 1].partition("/")
            interfaces.append(
                pb.NetworkInterface(
                    name=name, ip=ip, prefix_length=int(prefix or 0), is_up=True
                )
            )
    return links, interfaces


def _disk(
    request: nc.CheckRequest, host: SimHost, storage_root: str
) -> list[nc.Finding]:
    headroom = request.disk_headroom or 1.25
    need = 0
    roles: list[str] = []
    findings: list[nc.Finding] = []
    for path, role, wanted in request.paths:
        label = "image" if role == nc.IMAGE_STORE else role
        # An empty root is never guessed, and a filesystem that cannot be
        # measured is never a silent pass.
        if not path.strip() or host.disk_total_bytes is None:
            if wanted:
                findings.append(
                    _f(
                        "disk",
                        "disk",
                        nc.STATUS_WARN,
                        "disk.unmeasured",
                        path.strip(),
                        role=label,
                        need_bytes=wanted,
                    )
                )
            continue
        if wanted:
            need += wanted
            roles.append(label)
    if need:
        needed = int(need * headroom)
        fits = host.disk_free_bytes >= needed
        findings.insert(
            0,
            _f(
                "disk",
                "disk",
                nc.STATUS_OK if fits else nc.STATUS_BROKEN,
                "disk.fits" if fits else "disk.short",
                host.mount,
                mount=host.mount,
                available_bytes=host.disk_free_bytes,
                needed_bytes=needed,
                **{"for": roles},
                headroom_percent=round((headroom - 1.0) * 100),
            ),
        )
    if not findings:
        return [_f("disk", "disk", nc.STATUS_OK, "disk.nothing_to_write")]
    return findings


def _shape(request: nc.CheckRequest, host: SimHost) -> nc.Finding | None:
    shape = memory_shape.summarize(
        host.page_size, memory_shape.parse_buddyinfo(host.buddyinfo)
    )
    if shape is None:
        return None
    below = (
        request.shape_fragmented_below_percent or memory_shape.FRAGMENTED_BELOW_PERCENT
    )
    minimum = request.shape_min_free_bytes or memory_shape.MIN_FREE_BYTES
    fragmented = shape["free_bytes"] >= minimum and shape["contiguous_percent"] < below
    normal = memory_shape.summarize_zone(
        host.page_size, memory_shape.parse_zone(host.buddyinfo, "Normal"), minimum
    )
    if normal["no_unbroken_block"]:
        reason = "memory_shape.no_unbroken_block"
    else:
        reason = "memory_shape.fragmented" if fragmented else "memory_shape.contiguous"
    return _f(
        "memory_shape",
        "memory_shape",
        nc.STATUS_WARN if fragmented or normal["no_unbroken_block"] else nc.STATUS_OK,
        reason,
        **normal,
        page_size_bytes=shape["page_size_bytes"],
        free_bytes=shape["free_bytes"],
        contiguous_bytes=shape["contiguous_bytes"],
        contiguous_percent=float(shape["contiguous_percent"]),
        largest_block_bytes=shape["largest_block_bytes"],
        fragmented=fragmented,
    )
