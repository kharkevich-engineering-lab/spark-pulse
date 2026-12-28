"""What every node is doing, asked of every node the same way.

The monitoring page used to run ``nvidia-smi``, ``free`` and ``df`` in this
process and show the answers. On one machine that reads as "the cluster"; on
four it is one Spark out of four, and the page does not say which. There was no
node parameter anywhere in the chain — not in the API, not in the page — so an
operator with a cluster was looking at whichever machine the control plane
happened to be installed on and had no way to tell.

Now each node is asked for its own stats through its own agent, including the
machine this process runs on. That is the same rule the container operations
follow: ``service_for`` has no local branch, and the control node reaches its
own agent over loopback exactly as it reaches a peer. A node that cannot be
asked is *unreachable and unknown*, with the reason attached — never an empty
panel that reads as an idle machine.

Two conversions happen here and nowhere else:

* **Units.** The protocol is bytes and the page is what an operator reads:
  megabytes for memory, bytes for disks, percentages as given. The proto
  message is the wire format, not the view model.
* **Absence.** Every GPU measurement is optional, because a GB10 reports
  ``[N/A]`` for GPU memory — the pool is unified — and a zero there would make
  a full machine look empty. ``memory_supported`` is how the page already says
  that, so absence becomes that flag rather than a number.

Tracking is the third thing, and it is decided here for the same reason: the
node reports which container a process is in, and only the control plane knows
which containers are *its own*. Each node's managed-container list answers that
in one call, and it names the deployment too — so a held GPU says which
deployment holds it, rather than only whether somebody claims it.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.tools import memory_shape
from spark_pulse.tools.labels import DEPLOYMENT_LABEL, is_infrastructure

from spark_pulse.tools.redaction import failure_line

logger = logging.getLogger(__name__)

#: Bytes in a megabyte, as `free -m` and the page both mean it.
MIB = 1024 * 1024

#: How many nodes are asked at once. A cluster is small and the call is short.
MAX_PARALLEL_NODES = 8


def _services(services: Any | None = None) -> Callable[[Any], Any]:
    """The resolver every node is reached through."""
    if services is not None:
        return services
    return tools.node_service.NodeServices()


# ── One node ─────────────────────────────────────────────────────────────────


def _gpu(stat: Any) -> dict[str, Any]:
    """One GPU, in the shape the page has always read.

    ``memory_supported`` is the honest rendering of an absent measurement: a
    GB10 publishes no per-GPU memory because the pool is unified, and the page
    says so in words rather than drawing a bar at zero.
    """
    supported = stat.HasField("memory_total_bytes") and stat.memory_total_bytes > 0
    return {
        "index": stat.index,
        "gpu": f"GPU {stat.index}",
        "uuid": stat.uuid,
        "name": stat.name,
        "memory_total": stat.memory_total_bytes // MIB if supported else 0,
        "memory_used": (
            stat.memory_used_bytes // MIB if stat.HasField("memory_used_bytes") else 0
        ),
        "memory_free": (
            stat.memory_free_bytes // MIB if stat.HasField("memory_free_bytes") else 0
        ),
        "memory_supported": supported,
        "temperature": (
            stat.temperature_celsius if stat.HasField("temperature_celsius") else None
        ),
        "utilization": (
            stat.utilization_percent if stat.HasField("utilization_percent") else None
        ),
        "power_draw": stat.power_watts if stat.HasField("power_watts") else None,
        "power_limit": (
            stat.power_limit_watts if stat.HasField("power_limit_watts") else None
        ),
        # A Mac's GPU shares the host's memory, and this is how much of it Metal
        # recommends one process keeps resident; ``wired_limit_mb`` raises it.
        "working_set": (
            stat.working_set_bytes // MIB
            if stat.HasField("working_set_bytes")
            else None
        ),
        # Null when unread, unlike ``memory_used``, which is 0 for a pool that is
        # not the GPU's own.
        "working_set_used": (
            stat.memory_used_bytes // MIB
            if stat.HasField("working_set_bytes") and stat.HasField("memory_used_bytes")
            else None
        ),
        "wired_limit_mb": (
            stat.wired_limit_mb if stat.HasField("wired_limit_mb") else None
        ),
        **_nvml_fields(stat),
    }


#: What only the NVML sensor reads (#304), passed through under the protocol's
#: own names: ``None`` where the device does not support it or nvidia-smi
#: answered instead, never a zero. The node page's GPU section shows them.
NVML_FIELDS = (
    "graphics_clock_mhz",
    "graphics_clock_max_mhz",
    "sm_clock_mhz",
    "sm_clock_max_mhz",
    "video_clock_mhz",
    "video_clock_max_mhz",
    "mem_clock_mhz",
    "mem_clock_max_mhz",
    "performance_state",
    "ecc_corrected",
    "ecc_uncorrected",
    "energy_millijoules",
    "pcie_gen",
    "pcie_width",
    "driver_version",
    "cuda_driver_version",
)


def _nvml_fields(stat: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        name: getattr(stat, name) if stat.HasField(name) else None
        for name in NVML_FIELDS
    }
    # ``None`` is not measured; ``[]`` is measured with none active. ``idle``
    # is in the list when NVML says so and is not a fault.
    measured = stat.HasField("throttle_reasons")
    out["throttle_reasons"] = list(stat.throttle_reasons.active) if measured else None
    out["throttle_faults"] = (
        throttle_faults(stat.throttle_reasons.active) if measured else None
    )
    return out


#: The throttle reasons that mean something is holding the clocks down, by the
#: kind the page names. ``idle`` (nothing running), ``sync_boost``, the two
#: clock settings and any name this build does not know are not faults: they
#: stay in ``throttle_reasons`` and never become a chip or a finding.
FAULT_THROTTLE_REASONS = {
    "sw_power_cap": "power_cap",
    "hw_power_brake_slowdown": "power_brake",
    "hw_slowdown": "hw_slowdown",
    "hw_thermal_slowdown": "thermal",
    "sw_thermal_slowdown": "thermal",
}

#: The order the kinds are listed in, once each.
FAULT_ORDER = ("power_cap", "thermal", "power_brake", "hw_slowdown")


def throttle_faults(reasons: Any) -> list[str]:
    """The fault kinds among ``reasons``: ``[]`` when none is a fault."""
    kinds = {FAULT_THROTTLE_REASONS[r] for r in reasons if r in FAULT_THROTTLE_REASONS}
    return [kind for kind in FAULT_ORDER if kind in kinds]


def _percent(stats: Any, field: str) -> float | None:
    """A CPU reading in percent, or ``None``: an agent older than the field, the
    first read, or a counter that went backwards. Never 0 for "unknown"."""
    return round(getattr(stats, field), 1) if stats.HasField(field) else None


def _hottest_sensor(stats: Any) -> dict[str, Any] | None:
    """The hottest sensor the node publishes, or ``None`` when it says none."""
    if not stats.HasField("hottest_sensor_celsius"):
        return None
    return {
        "celsius": round(stats.hottest_sensor_celsius, 1),
        "name": stats.hottest_sensor_name or None,
    }


def _cpu(stats: Any) -> dict[str, Any] | None:
    """Host memory in megabytes, which is what `free -m` gave the page.

    ``None`` when the node sent no memory section (it was not asked, or could
    not read it): a node with nothing free is a different statement from a node
    that did not say.
    """
    if not stats.HasField("memory"):
        return None
    memory = stats.memory
    total = memory.total_bytes // MIB
    used = memory.used_bytes // MIB
    available = memory.available_bytes // MIB
    return {
        "total": total,
        "used": used,
        # `free -m` reports free and available separately and the page shows
        # both; the protocol carries available, which is the one that matters.
        "free": available,
        "available": available,
        "usage_percent": round(used / total * 100, 1) if total else 0,
    }


def _disks(stats: Any) -> list[dict[str, Any]]:
    return [
        {
            "mount": disk.mount,
            "total": disk.total_bytes,
            "used": disk.used_bytes,
            "free": disk.free_bytes,
            "usage_percent": (
                round(disk.used_bytes / disk.total_bytes * 100, 1)
                if disk.total_bytes
                else 0.0
            ),
        }
        for disk in stats.disks
    ]


def _process_gpu_uuid(gpus: Any) -> str:
    """The GPU a process is on, or "" when that is not actually known.

    ``GpuProcess`` (``agent.proto``) carries no GPU index or uuid of its own —
    ``nvidia-smi --query-compute-apps`` is asked for pid/name/memory only —
    so a process cannot be tied to a *specific* GPU here. A single-GPU node
    has only one answer, so that is unambiguous. A multi-GPU node does not:
    reporting every process against ``gpus[0]`` would put a process running
    on GPU 1 onto GPU 0's card, which is worse than saying nothing, the same
    reasoning `memory_supported: false` follows elsewhere in this module.
    Fixing this for real needs the agent to report per-process GPU identity
    (``nvidia-smi`` does support a ``gpu_uuid`` field on the compute-apps
    query) — a proto and ``agent/src/executor/stats.rs`` change, not one that
    belongs in this file.
    """
    if len(gpus) == 1:
        return gpus[0].uuid
    return ""


def _memory_shape(stats: Any) -> dict[str, Any] | None:
    """How the free memory is cut up, or ``None`` when the node did not say.

    An agent older than the field sends no ``buddy``, and one that could not
    read ``/proc/buddyinfo`` says why in ``unavailable``; either way the page
    shows the reading as absent, never as a machine with nothing free.
    """
    if not stats.HasField("buddy"):
        return None
    return memory_shape.summarize(stats.buddy.page_size_bytes, stats.buddy.free_blocks)


#: ``kern.memorystatus_vm_pressure_level``, by the word the page shows.
MAC_PRESSURE_LEVELS = {1: "normal", 2: "warning", 4: "critical"}

#: ``NSProcessInfo.thermalState``, by its name.
MAC_THERMAL_STATES = {0: "nominal", 1: "fair", 2: "serious", 3: "critical"}

#: How the id of a run on a Mac starts: its launchd label.
MAC_RUN_PREFIX = "com.sparkpulse.run."


def _mac_pressure(stats: Any) -> dict[str, Any] | None:
    """How short of memory a Mac's kernel says it is; ``None`` elsewhere."""
    if not stats.HasField("mac_pressure"):
        return None
    pressure = stats.mac_pressure
    return {
        "level": MAC_PRESSURE_LEVELS.get(pressure.level, "unknown"),
        "available_percent": (
            pressure.available_percent
            if pressure.HasField("available_percent")
            else None
        ),
        "wired": pressure.wired_bytes // MIB,
        "compressed": pressure.compressed_bytes // MIB,
        "swap_used": (
            pressure.swap_used_bytes // MIB
            if pressure.HasField("swap_used_bytes")
            else None
        ),
    }


def _of_a_mac(stats: Any) -> bool:
    """Whether a Mac's agent answered: only one reports a working set."""
    return stats.HasField("mac_pressure") or any(
        gpu.HasField("working_set_bytes") for gpu in stats.gpus
    )


def _owner_key(container_id: str) -> str:
    """What a container is matched by: its short id, or a Mac run's whole one,
    which starts with the same words as every other's."""
    if container_id.startswith(MAC_RUN_PREFIX):
        return container_id
    return container_id[:12]


def _processes(stats: Any, owners: dict[str, dict[str, str]]) -> list[dict[str, Any]]:
    """GPU processes, each said to be ours or not, and whose.

    ``owners`` maps a container id prefix to the deployment that container
    belongs to. The node cannot decide this — it does not know what the control
    plane started — and the control plane cannot see the process without the
    node. Each half is asked for what only it has.
    """
    rows = []
    gpu_uuid = _process_gpu_uuid(stats.gpus)
    for process in stats.processes:
        container = _owner_key(process.container_id or "")
        owner = owners.get(container) if container else None
        rows.append(
            {
                "gpu_uuid": gpu_uuid,
                "pid": process.pid,
                "process_name": process.name,
                "used_memory": (
                    process.used_memory_bytes // MIB
                    if process.HasField("used_memory_bytes")
                    else 0
                ),
                # A Mac counts GPU time per process, not memory.
                "gpu_percent": (
                    process.gpu_percent if process.HasField("gpu_percent") else None
                ),
                "container_id": container,
                "is_tracked": owner is not None,
                "deployment": (owner or {}).get("deployment", ""),
                "container_name": (owner or {}).get("name", ""),
            }
        )
    return rows


def _owners(service: Any, mac: bool = False) -> dict[str, dict[str, str]]:
    """Container id -> what the control plane started it for, on one node.

    Managed containers only, which is exactly the question: a container this
    control plane labelled is one it started. A node that cannot answer leaves
    the map empty, so its processes read as unclaimed rather than the call
    failing — the stats are still worth showing.
    """
    owners: dict[str, dict[str, str]] = {}
    try:
        # A Mac holds launchd jobs, and its agent has its own question for them.
        listed = service.list_native() if mac else service.list_managed_containers()
        containers = listed or []
    except Exception as exc:  # noqa: BLE001 — a node that answered stats but not this
        logger.debug("could not list managed containers: %s", exc)
        return owners
    for container in containers:
        labels = getattr(container, "labels", {}) or {}
        if is_infrastructure(labels):
            continue  # the registry is the control plane's, not a run's
        owners[_owner_key(str(getattr(container, "id", "")))] = {
            "name": str(getattr(container, "name", "")),
            "deployment": str(labels.get(DEPLOYMENT_LABEL, "")),
        }
    return owners


#: A GB10's memory: one pool shared with the host, which ``nvidia-smi``
#: reports as ``[N/A]``. The figure a fraction is taken of is ``MemTotal``.
MEMORY_UNIFIED = "unified"
#: A card with its own memory (an RTX 3060's 12 GB), which ``nvidia-smi``
#: reports. Host RAM is not what an engine on it budgets against (#171).
MEMORY_DISCRETE = "discrete"


@dataclass
class NodeMemory:
    """What a node's memory is, as its own stats say.

    ``model`` is :data:`MEMORY_UNIFIED` or :data:`MEMORY_DISCRETE` (empty for
    a node that reports neither a GPU nor host memory). ``free_bytes`` is what
    is free *now* in that pool — on a discrete card it is the number vLLM's
    startup check compares against, and it counts every holder, ours or not:
    a training job in somebody else's container holds VRAM no record of ours
    knows about.
    """

    model: str = ""
    total_bytes: int | None = None
    free_bytes: int | None = None
    held: dict[str, int | None] = field(default_factory=dict)
    #: What of ``total_bytes`` is the host's and not a run's; ``None`` leaves it
    #: to the caller's rule for the model.
    reserve_bytes: int | None = None
    #: A Mac's memory pressure (:data:`MAC_PRESSURE_LEVELS`); empty elsewhere.
    pressure: str = ""


def node_memory(service: Any) -> NodeMemory:
    """The node's memory model, its pool and who of ours holds what in it.

    Raises when the node cannot be asked; the caller decides what an
    unanswered node means.
    """
    stats = service.get_node_stats()
    memory = NodeMemory()
    for gpu in stats.gpus:
        if gpu.HasField("memory_total_bytes") and gpu.memory_total_bytes > 0:
            # One GPU per node is what a rank occupies; the first is the one.
            memory.model = MEMORY_DISCRETE
            memory.total_bytes = int(gpu.memory_total_bytes)
            if gpu.HasField("memory_free_bytes"):
                memory.free_bytes = int(gpu.memory_free_bytes)
            break
    if not memory.model and _of_a_mac(stats):
        _mac_memory(stats, memory)
    elif not memory.model and stats.HasField("memory") and stats.memory.total_bytes > 0:
        memory.model = MEMORY_UNIFIED
        memory.total_bytes = int(stats.memory.total_bytes)
        memory.free_bytes = int(stats.memory.available_bytes) or None
    memory.held = _held(stats, service)
    return memory


def _mac_memory(stats: Any, memory: NodeMemory) -> None:
    """A Mac's pool: what Metal lets the GPU keep resident, not all there is.

    macOS already keeps the rest for itself (4.5 of the 16 GB of a mini), so
    the host reserve is only what is missing from that, which is something
    when ``iogpu.wired_limit_mb`` was raised. A Mac whose working set was not
    read has no total: the whole of its memory would be the wrong one.
    """
    from spark_pulse.tools.memory_budget import OS_RESERVE_BYTES

    memory.model = MEMORY_UNIFIED
    memory.pressure = (_mac_pressure(stats) or {}).get("level", "")
    gpu = next((g for g in stats.gpus if g.HasField("working_set_bytes")), None)
    if gpu is None or not gpu.working_set_bytes:
        return
    total = memory.total_bytes = int(gpu.working_set_bytes)
    rooms = []
    if gpu.HasField("memory_used_bytes"):
        rooms.append(max(0, total - int(gpu.memory_used_bytes)))
    if stats.HasField("memory") and stats.memory.total_bytes > 0:
        rooms.append(min(total, int(stats.memory.available_bytes)))
        kept_back = max(0, int(stats.memory.total_bytes) - total)
        memory.reserve_bytes = max(0, OS_RESERVE_BYTES - kept_back)
    memory.free_bytes = min(rooms) if rooms else None


def memory_by_deployment(service: Any) -> tuple[int | None, dict[str, int | None]]:
    """A node's total memory, and what each deployment's containers hold on it.

    The same two halves :func:`_processes` joins for the page — the node says
    which container a GPU process is in and how much it holds, the managed
    container list says which deployment that container belongs to — summed
    per deployment, for the memory budget a deploy is planned against.

    The total is a GPU's own when one reports it, and ``MemTotal`` otherwise:
    on a GB10 the pool is unified and ``nvidia-smi`` says ``[N/A]``, so the
    host figure *is* the figure a fraction is taken of. ``None`` when neither
    is reported. A deployment whose process reports no memory maps to
    ``None`` — unknown, not zero — and a deployment with no process at all is
    absent. Raises when the node cannot be asked; the caller decides what an
    unanswered node means.
    """
    memory = node_memory(service)
    return memory.total_bytes, memory.held


def _held(stats: Any, service: Any) -> dict[str, int | None]:
    """What each deployment's containers hold, from the node's process table."""
    owners = _owners(service, _of_a_mac(stats))
    held: dict[str, int | None] = {}
    for process in stats.processes:
        container = _owner_key(process.container_id or "")
        deployment = (owners.get(container) or {}).get("deployment", "")
        if not container or not deployment:
            continue
        if not process.HasField("used_memory_bytes"):
            held[deployment] = None
        elif deployment not in held or held[deployment] is not None:
            held[deployment] = (held.get(deployment) or 0) + int(
                process.used_memory_bytes
            )
    return held


def _empty_block(**fields: Any) -> dict[str, Any]:
    block = {
        "gpu": [],
        "gpu_source": None,
        "gpu_source_detail": None,
        "cpu": None,
        "cpu_count": None,
        "load_average_1m": None,
        "cpu_percent": None,
        "cpu_busiest_core_percent": None,
        "hottest_sensor": None,
        "memory_shape": None,
        "mac_pressure": None,
        "thermal_state": None,
        "disk": [],
        "processes": [],
        "unavailable": [],
        "reachable": False,
        "error": None,
    }
    block.update(fields)
    return block


def for_node(node: Any, services: Any | None = None) -> dict[str, Any]:
    """Ask one node what it is doing.

    An unreachable node is answered honestly rather than skipped: the row is
    there, it says it could not be asked, and it says why. A missing row and a
    quiet machine look the same on a page, and only one of them is fine.
    """
    resolve = _services(services)
    try:
        service = resolve(node)
        stats = service.get_node_stats()
    except Exception as exc:  # noqa: BLE001 — every node reaches this the same way
        return _empty_block(error=str(exc)[:500])

    return _empty_block(
        reachable=True,
        gpu=[_gpu(gpu) for gpu in stats.gpus],
        # Which reader answered (`nvml` · `nvidia-smi` · `iokit` · `none`); `None` from an
        # agent older than the field, or a call that did not ask for GPUs.
        gpu_source=stats.gpu_source or None,
        gpu_source_detail=stats.gpu_source_detail or None,
        cpu=_cpu(stats),
        memory_shape=_memory_shape(stats),
        mac_pressure=_mac_pressure(stats),
        thermal_state=(
            MAC_THERMAL_STATES.get(stats.thermal_state)
            if stats.HasField("thermal_state")
            else None
        ),
        disk=_disks(stats),
        processes=_processes(stats, _owners(service, _of_a_mac(stats))),
        unavailable=list(stats.unavailable),
        cpu_count=stats.cpu_count if stats.HasField("cpu_count") else None,
        load_average_1m=(
            stats.load_average_1m if stats.HasField("load_average_1m") else None
        ),
        hottest_sensor=_hottest_sensor(stats),
        cpu_percent=_percent(stats, "cpu_percent"),
        cpu_busiest_core_percent=_percent(stats, "cpu_busiest_core_percent"),
    )


# ── Every node ───────────────────────────────────────────────────────────────


def _registry_nodes() -> list[Any]:
    """The registry's records, control plane first. Empty when unreadable."""
    try:
        return [
            n
            # registry-all: an inert control row is shown unreachable and never
            # asked (see the callers); only a node awaiting approval is left out.
            for n in tools.node_registry.list_nodes()
            if getattr(n, "state", "") != "awaiting_approval"
        ]
    except Exception as exc:  # noqa: BLE001 — a registry we cannot read
        logger.warning("could not read the node registry: %s", exc)
        return []


def _node_for(record: Any) -> Any:
    """The node reference for a registry record."""
    if getattr(record, "is_control_plane", False):
        return tools.node_service.control_node(address=record.address or "")
    return tools.node_service.node_for(
        record.address, ssh_user=getattr(record, "ssh_user", "") or ""
    )


def collect(services: Any | None = None) -> dict[str, Any]:
    """Every registered node's live stats, control plane first.

    One shape, whatever the cluster size. There was a flat copy of the control
    node's own block beside this for readers written before the answer covered
    more than one machine; it went with them, because a payload that answers
    twice invites a page to read the wrong half and call it the cluster.
    """
    records = _registry_nodes()
    if not records and not config.control_agent_enabled:
        # Control-only: this machine is not a node, so nothing is asked of it.
        return {"nodes": []}
    if not records:
        # No registry at all: this process still runs on a machine, and that
        # machine still has a GPU worth reporting.
        control = for_node(tools.node_service.control_node(), services)
        control.update({"id": "control", "name": "this node", "address": ""})
        control["is_control_plane"] = True
        return {"nodes": [control]}

    def _one(record: Any) -> dict[str, Any]:
        if tools.node_registry.is_inert_control(record):
            # A control row left by an earlier run: shown, not asked.
            block = _empty_block(
                error="this control plane runs no agent of its own (control-only)"
            )
        else:
            block = for_node(_node_for(record), services)
        # Whether the GPU sensor is watching for Xid errors (#317), from the
        # node events sampler's last answer; ``None`` is not known.
        block["gpu_events"] = tools.node_events.get_sampler().source(
            str(getattr(record, "id", "") or ""), "sensor"
        )
        # What the node's memory guard last said, so a warning that is open
        # shows on the overview; ``None`` is a node the sampler has not asked.
        block["memory_guard"] = tools.host_signals.get_sampler().guard(
            str(getattr(record, "id", "") or "")
        )
        block.update(
            {
                "id": getattr(record, "id", ""),
                "name": getattr(record, "name", "") or getattr(record, "address", ""),
                "address": getattr(record, "address", ""),
                "is_control_plane": bool(getattr(record, "is_control_plane", False)),
            }
        )
        return block

    with ThreadPoolExecutor(
        max_workers=max(1, min(MAX_PARALLEL_NODES, len(records)))
    ) as pool:
        blocks = list(pool.map(_one, records))

    return {"nodes": blocks}


# ── Ending a process ─────────────────────────────────────────────────────────


def terminate(
    pid: int,
    address: str = "",
    force: bool = False,
    services: Any | None = None,
) -> dict[str, Any]:
    """End one GPU process, on whichever node it is running on.

    Two ways, and which one is right is a fact about the process rather than
    about the machine it is on. A process inside a container this control plane
    started is ended by stopping that container: killing the process inside it
    leaves the container behind, and the runtime restarts it or the ports stay
    held. Anything else is signalled directly.

    The old implementation could only do this for the control node, because it
    was ``os.kill`` in this process. That made the button on every other node's
    rows a lie.
    """
    resolve = _services(services)
    node = tools.node_service.node_for(address)
    try:
        service = resolve(node)
    except Exception as exc:  # noqa: BLE001 — a node with no agent
        return {"killed": False, "pid": pid, "error": failure_line(exc, 500)}

    # Only a process the node lists on its GPU: the caller's number alone could
    # name anything the operator runs there.
    try:
        stats = service.get_node_stats()
    except Exception as exc:  # noqa: BLE001 — not known to be on the GPU
        return {
            "killed": False,
            "pid": pid,
            "unread": True,
            "error": f"the node's GPU processes could not be read: {exc}"[:500],
        }
    if not any(p.pid == int(pid) for p in stats.processes):
        return {
            "killed": False,
            "pid": pid,
            "error": "no such process in the node's GPU list",
        }
    owner = _owner_of(service, stats, pid)
    try:
        if owner is not None and owner.get("name"):
            stopped = bool(service.stop_container(owner["name"]))
            return {
                "killed": stopped,
                "pid": pid,
                "container": owner["name"],
                "deployment": owner.get("deployment", ""),
                "error": None if stopped else "the container did not stop",
            }
        termination = service.terminate_process(int(pid), bool(force))
    except Exception as exc:  # noqa: BLE001 — the node answered, or did not
        return {"killed": False, "pid": pid, "error": str(exc)[:500]}

    return {
        "killed": bool(termination.terminated),
        "pid": pid,
        "error": termination.detail or None,
    }


def _owner_of(service: Any, stats: Any, pid: int) -> dict[str, str] | None:
    """The managed container holding ``pid`` on this node, if any."""
    container = next(
        (p.container_id for p in stats.processes if p.pid == int(pid)),
        "",
    )
    if not container:
        return None
    return _owners(service, _of_a_mac(stats)).get(_owner_key(container))


__all__ = ["MIB", "collect", "for_node", "memory_by_deployment", "terminate"]
