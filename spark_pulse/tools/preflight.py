"""Pre-flight — what is missing, on which node, and what to do about it.

Section 8 of ``docs/design/cluster-agent-plan.md`` asks for *diagnostics rather than
mysteries*, and the deploy path is where the mysteries are most expensive: an
image that is not there costs twenty minutes, a model that is half-copied costs
an hour and then fails, and a pinned interface that does not exist kills the
collective outright with a message nobody outside NCCL can read. All of those
are knowable in seconds, before anything starts. This module knows them.

**Every check reports four things**: the node it ran on, what was observed,
what to do about it, and a status of ``pass``, ``warn`` or ``fail``. A check
that cannot name a remedy is not worth running, so ``remedy`` is filled on
every non-passing result.

**Warn is not a weak fail.** A node that needs a 26 GB pull will deploy
perfectly; it will just take a while. A node we cannot reach will not deploy at
all. Collapsing those into one "worst status" is what makes a pre-flight
useless — an operator learns to ignore it, because it is always red. So
:func:`verdict_for` produces three verdicts:

* ``blocked`` — at least one check failed. The deploy cannot proceed.
* ``slow`` — nothing failed, but something must move bytes first. It will work;
  budget the time.
* ``ready`` — nothing failed and nothing must transfer. Advisories may still be
  attached (unreported GPU memory is one, on this hardware always).

**One transport, through the agent.** Container facts — is the image here, at
which digest — go through the node service, which phase C bound to a node at
construction so no call can silently ask the wrong machine. Host facts — a GPU,
a port, an interface, free disk, the container runtime — are the node's own
agent's to read *and judge* (#364, #365): the pre-flight sends one ``CheckNode``
naming what this deploy needs on the node (the ports it binds, the interface
names it pins, the paths and how many bytes each needs) and the policy a verdict
rests on, and the agent answers with a typed finding per check — a status, a
``reason_code`` and the readings. No shell is sent and nothing is parsed here;
this module turns each ``reason_code`` into the operator's words and adds what
only the control plane knows (the fleet's fabric, the model's presence, the
memory budget, the verdict). The control node is reached over its own agent
(loopback), exactly as a peer is. A node that cannot be asked at all reads as
unreachable; an agent that predates the operation reads as one to update,
never as a node whose docker is missing.

**One hardware fact is baked in.** ``nvidia-smi`` reports no GPU memory at all
on a DGX Spark — total, used and free all come back ``[N/A]``, because the GPU
shares the 121 GB unified pool. A capacity check that believes the zeros
reports a node with no memory, which is both wrong and alarming. So the GPU
check reads ``MemAvailable`` from ``/proc/meminfo`` instead, and a node is
*never* failed for memory ``nvidia-smi`` declined to report; the figure is
called unavailable, in words.

Nothing here starts a deployment or is wired into the deploy path: it is a
report. The coordinator wires it in once the parallel start-path work lands.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from spark_pulse.agent.errors import agent_too_old
from spark_pulse import tools
from spark_pulse.agent import checks as node_checks
from spark_pulse.tools import backends, discovery
from spark_pulse.tools.backends import runtime_report
from spark_pulse.tools.backends.native import launch as native_launch
from spark_pulse.tools import memory_shape, vram

logger = logging.getLogger(__name__)

# ── Vocabulary ───────────────────────────────────────────────────────────────

#: A check's outcome. ``warn`` is a first-class answer, not a soft failure.
STATUS_PASS = "pass"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUSES = (STATUS_PASS, STATUS_WARN, STATUS_FAIL)

#: The overall answer. See the module docstring for why there are three.
VERDICT_READY = "ready"
VERDICT_SLOW = "slow"
VERDICT_BLOCKED = "blocked"
VERDICTS = (VERDICT_READY, VERDICT_SLOW, VERDICT_BLOCKED)

#: Check identifiers, in the order they are reported.
CHECK_REACHABILITY = "reachability"
CHECK_DOCKER = "docker"
CHECK_TOOLKIT = "nvidia_toolkit"
CHECK_GPU = "gpu"
CHECK_IMAGE = "image"
CHECK_MODEL = "model"
CHECK_PORTS = "ports"
CHECK_INTERFACES = "interfaces"
CHECK_FABRIC = "fabric"
CHECK_DISK = "disk"
CHECK_VRAM = "vram"
CHECK_MEMORY = "memory"
CHECK_MEMORY_SHAPE = "memory_shape"
CHECK_AGENT = "agent"
CHECK_MODS = "mods"
CHECK_SPLIT = "split"

CHECK_ORDER = (
    CHECK_REACHABILITY,
    CHECK_DOCKER,
    CHECK_TOOLKIT,
    CHECK_GPU,
    CHECK_IMAGE,
    CHECK_MODEL,
    CHECK_PORTS,
    CHECK_INTERFACES,
    CHECK_FABRIC,
    CHECK_SPLIT,
    CHECK_DISK,
    CHECK_MEMORY,
    CHECK_VRAM,
    CHECK_MEMORY_SHAPE,
    CHECK_AGENT,
    CHECK_MODS,
)

#: Headroom demanded beyond the bytes that must actually land, as a multiplier.
#: A pull unpacks as well as downloads, so "exactly enough" is not enough.
DISK_HEADROOM = 1.25

_GIB = 1024**3


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _bytes(value: int | float | None) -> str:
    """Human-readable byte count, in the units an operator budgets time in."""
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"  # pragma: no cover — unreachable, GB terminates


# ── The report shapes ────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class NodeTarget:
    """One machine the pre-flight runs against.

    Built from the node registry when the address is known there, so a check
    can name the node the way the operator does rather than by IP, and so the
    interfaces check knows which names the plan will pin on it.
    """

    id: str
    label: str
    address: str
    is_control_plane: bool = False
    ssh_user: str = ""
    ethernet_interface: str = ""
    infiniband_interfaces: tuple[str, ...] = ()
    ranks: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["infiniband_interfaces"] = list(self.infiniband_interfaces)
        data["ranks"] = list(self.ranks)
        return data


@dataclass(frozen=True, slots=True)
class Check:
    """One check on one node: what it is, what we saw, what to do.

    ``costs_time`` is what separates a warning that costs time from one that
    costs nothing, and it is the only input to the ``slow`` verdict.
    ``delay_bytes`` says how much, when that is knowable — a model this control
    plane has never seen has a real transfer ahead of it and no size to put on
    it, and saying "0 bytes" there would be a lie the verdict then believes.
    """

    id: str
    title: str
    node: str
    node_id: str
    status: str
    observed: str
    remedy: str = ""
    delay_bytes: int = 0
    costs_time: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.status == STATUS_FAIL

    @property
    def delays(self) -> bool:
        return self.status == STATUS_WARN and (self.costs_time or self.delay_bytes > 0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _check(
    check_id: str,
    title: str,
    target: NodeTarget,
    status: str,
    observed: str,
    remedy: str = "",
    delay_bytes: int = 0,
    costs_time: bool = False,
    **detail: Any,
) -> Check:
    """Build a check, naming the node it ran on in every case."""
    return Check(
        id=check_id,
        title=title,
        node=target.label,
        node_id=target.id,
        status=status,
        observed=observed,
        remedy=remedy,
        delay_bytes=int(delay_bytes),
        costs_time=bool(costs_time or delay_bytes > 0),
        detail=detail,
    )


# ── The node checker ─────────────────────────────────────────────────────────


class AgentNodeChecker:
    """One node's own agent, asked for its node-local checks.

    The one transport the pre-flight uses for host facts. The request travels as
    a ``CheckNode`` operation to the node service the resolver binds to a node,
    so no call can ask the wrong machine — the control node included, over
    loopback. The service is resolved lazily, inside :meth:`check`, so a runtime
    that is not up yet reads as unreachable rather than raising out of a whole
    node's gather. A transport failure (no agent, a dropped connection) is
    :class:`~spark_pulse.agent.checks.NodeChecksUnavailable`; an agent too old
    to know the operation is the same exception with ``outdated`` set, because
    what the operator does about it is update the agent.
    """

    def __init__(
        self,
        resolve: Callable[[Any], Any],
        node: Any,
        label: str = "",
        target: NodeTarget | None = None,
    ):
        self._resolve = resolve
        self._node = node
        self.label = label
        self._target = target
        #: ``time.monotonic()`` by which an answer is no longer wanted. Set by a
        #: caller that has its own deadline; the agent call is bounded by what
        #: is left of it, so the work ends and is not only abandoned.
        self.deadline: float | None = None

    def check(self, request: node_checks.CheckRequest) -> node_checks.NodeChecks:
        from spark_pulse.agent.errors import NodeOperationError, NodeUnreachable

        try:
            service = self._resolve(self._node)
            if self.deadline is None:
                reply = service.check_node(request.to_pb())
            else:
                left = self.deadline - time.monotonic()
                if left <= 0:
                    raise node_checks.NodeChecksUnavailable(
                        "no answer within the time allowed"
                    )
                reply = service.check_node(request.to_pb(), timeout=left)
        except NodeUnreachable as exc:
            raise node_checks.NodeChecksUnavailable(
                str(exc) or type(exc).__name__
            ) from exc
        except NodeOperationError as exc:
            reason = exc.error_message or str(exc) or type(exc).__name__
            raise node_checks.NodeChecksUnavailable(
                reason, outdated=agent_too_old(exc)
            ) from exc
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            raise node_checks.NodeChecksUnavailable(
                str(exc) or type(exc).__name__
            ) from exc
        return node_checks.NodeChecks.from_pb(reply)

    def fabric(self, node_count: int = 1) -> Any | None:
        if self._target is None:
            return None
        from_heartbeat = _fabric_from_agent(self._target, node_count)
        if from_heartbeat is not None:
            return from_heartbeat
        # A heartbeat with no RoCE links: ask for the same read directly.
        try:
            reply = self.check(node_checks.CheckRequest(checks=[node_checks.FABRIC]))
        except node_checks.NodeChecksUnavailable:
            return None
        return discovery.fabric_from_facts(reply, node_count=node_count)


def checker_for(
    target: NodeTarget, services: Callable[[Any], Any] | None = None
) -> node_checks.Checker:
    """The node checker bound to ``target`` — its own agent.

    Uses the same node-service resolver as the container-fact checks, so both
    halves of the pre-flight reach a node exactly one way. The control node is
    resolved with an empty address and ``is_self`` set, which reaches its own
    agent over loopback. Overridden wholesale by ``spark_pulse.mock.preflight``,
    so simulation swaps the transport at one place rather than branching inside
    every check.
    """
    resolve = services or tools.node_service.NodeServices()
    node = tools.node_service.Node(
        id=target.id,
        address="" if target.is_control_plane else target.address,
        is_self=target.is_control_plane,
        ssh_user=target.ssh_user,
    )
    return AgentNodeChecker(resolve, node, label=target.label, target=target)


# ── What this deploy needs on a node ─────────────────────────────────────────

#: Words for the three ports a run can bind, in the operator's report.
_PORT_LABELS = {"api": "API port", "rendezvous": "rendezvous port", "rpc": "RPC port"}


def _wanted_ports(
    target: NodeTarget, plan: dict[str, Any], node_count: int
) -> list[tuple[int, str, bool]]:
    """Every port this deployment binds on *this* node, and nothing else.

    Checked on peers too, not only the control plane: a rank binds its API port
    on its own machine, and the port that is free here is a statement about
    here. Which ports those are differs by role, and reporting one on the wrong
    machine is how a pre-flight comes to block a deploy over a port it never
    touches there:

    * the **API port** is rank zero's, but it is checked everywhere — a rank
      that lands on a node whose API port is taken is a rank that cannot
      serve, and the plan can still be re-pointed;
    * the **rendezvous port** is nuanced on purpose. Above one node the launch
      binds it and a conflict is fatal; at one node vLLM derives a file-based
      store and never binds it at all, so a busy port there is worth saying and
      not worth failing over;
    * the **RPC port** is the mirror image. llama.cpp's RPC style has no
      rendezvous: the *workers* are the servers, so the port is checked on
      every rank above zero and not on the head, which binds nothing and is
      merely the client that connects out.
    """
    wanted = [
        (int(plan.get("port") or 0), "api", True),
        (int(plan.get("rendezvous_port") or 0), "rendezvous", node_count > 1),
    ]
    if any(rank > 0 for rank in target.ranks):
        wanted.append((int(plan.get("rpc_port") or 0), "rpc", True))
    return [entry for entry in wanted if entry[0]]


def _on_mac(plan: dict[str, Any]) -> bool:
    """Whether the plan is of a run on a Mac: that one node, and no container."""
    return bool(plan.get("artifact"))


def _request_for(
    target: NodeTarget, plan: dict[str, Any], node_count: int
) -> node_checks.CheckRequest:
    """The one request that asks a node everything about it that is node-local.

    The disk is asked separately, once the bytes each node has to receive are
    known; the thresholds are product policy and travel with the request so the
    agent carries no second copy of them.
    """
    request = node_checks.CheckRequest(
        checks=(
            [
                node_checks.RUNTIME,
                node_checks.GPU,
                node_checks.MEMORY,
                node_checks.MEMORY_SHAPE,
                node_checks.PORTS,
            ]
            if not _on_mac(plan)
            else [node_checks.GPU, node_checks.MEMORY, node_checks.PORTS]
        ),
        ports=_wanted_ports(target, plan, node_count),
        shape_fragmented_below_percent=memory_shape.FRAGMENTED_BELOW_PERCENT,
        shape_min_free_bytes=memory_shape.MIN_FREE_BYTES,
        shape_huge_block_bytes=memory_shape.HUGE_BLOCK_BYTES,
    )
    if node_count >= 2:
        net, ib = _pinned(target, plan)
        if net or ib:
            request.checks.append(node_checks.INTERFACES)
            request.netdevs = sorted(net)
            request.ibdevs = sorted(ib)
    return request


# ── Context ──────────────────────────────────────────────────────────────────


@dataclass
class _NodeFacts:
    """Everything one node's agent told us, gathered once per run."""

    reachable: bool = True
    unreachable_reason: str = ""
    #: The agent answered "command carries no op": it predates ``CheckNode``.
    agent_outdated: bool = False
    #: What the run backend found about the node's container runtime: the
    #: daemon, how a container reaches the GPU, and what rootless Podman
    #: needs (#168). ``None`` until it has been asked.
    runtime: Any = None  # backends.runtime_report.RuntimeReport | None
    docker_root: str = ""
    #: The agent's reply to the node-local request, or ``None``.
    reply: node_checks.NodeChecks | None = None
    #: The disk findings, asked once the bytes to land are known; ``None`` when
    #: the node could not be asked.
    disk: list[node_checks.Finding] | None = None
    fabric: Any = None  # discovery.FabricConfig | None

    @property
    def gpus(self) -> list[dict[str, Any]]:
        return [g.to_dict() for g in self.reply.gpus] if self.reply else []

    @property
    def meminfo(self) -> dict[str, int]:
        info: dict[str, int] = {}
        if self.reply is not None:
            if self.reply.mem_total_bytes is not None:
                info["MemTotal"] = self.reply.mem_total_bytes
            if self.reply.mem_available_bytes is not None:
                info["MemAvailable"] = self.reply.mem_available_bytes
        return info

    def findings(self, check: str) -> list[node_checks.Finding]:
        return self.reply.of_check(check) if self.reply else []


def _gather(
    target: NodeTarget,
    checker: node_checks.Checker,
    plan: dict[str, Any],
    node_count: int = 1,
) -> _NodeFacts:
    """Ask one node everything node-local about it, once."""
    facts = _NodeFacts()
    try:
        reply = checker.check(_request_for(target, plan, node_count))
    except node_checks.NodeChecksUnavailable as exc:
        facts.reachable = False
        facts.unreachable_reason = exc.reason
        facts.agent_outdated = exc.outdated
        return facts
    facts.reply = reply
    if _on_mac(plan):
        # No container runtime to word, and no fabric. The engine lands where
        # the agent keeps engines.
        facts.docker_root = native_launch.ENGINES_ON_NODE
        return facts

    # The run backend words what the agent found about its runtime; the reply
    # it is handed is the one already in hand (#168, #365).
    facts.runtime = backends.backend_for().diagnose(
        _agent_node_id(target), target.label, check=lambda _request: reply
    )
    facts.docker_root = reply.storage_root
    facts.fabric = checker.fabric(node_count)
    return facts


def _measure_disk(
    target: NodeTarget,
    checker: node_checks.Checker,
    facts: _NodeFacts,
    image_needed: int,
    model_needed: int,
    hub_dir: str,
) -> None:
    """Ask the node whether its filesystems hold what has to land on them."""
    request = node_checks.CheckRequest(
        checks=[node_checks.DISK],
        paths=[
            # The root the first reply named; empty when the runtime did not
            # say, which the agent reports as unmeasured rather than guessing.
            (facts.docker_root, node_checks.IMAGE_STORE, image_needed),
            (_for_the_node(hub_dir), "weights", model_needed),
        ],
        disk_headroom=DISK_HEADROOM,
    )
    try:
        facts.disk = checker.check(request).of_check("disk")
    except node_checks.NodeChecksUnavailable:
        facts.disk = None


def _for_the_node(path: str) -> str:
    """A path of this machine's home, as each node's own agent will expand it.

    The control plane cannot know a peer's home, so a path under this
    machine's own is sent as ``~/…`` and every agent resolves it against its
    own (``HF_HOME`` outside the home is an explicit choice and goes as it is).
    """
    try:
        relative = Path(path).relative_to(Path.home())
    except ValueError:
        return path
    return f"~/{relative.as_posix()}"


def _agent_node_id(target: NodeTarget) -> str:
    """The id the node's agent connects under: the control node's is its own."""
    from spark_pulse.agent import runtime as agent_runtime

    if not target.is_control_plane:
        return target.id
    runtime = agent_runtime.current()
    return (runtime.control_node_id if runtime is not None else "") or target.id


def _fabric_from_agent(target: NodeTarget, node_count: int = 1) -> Any | None:
    """The node's fabric as its agent reported it on the last heartbeat.

    The agent reads ``/sys/class/infiniband`` and the addresses on every beat,
    so this is ``ibdev2netdev`` and ``ip addr`` without a login — and it is
    what ``/api/fabric`` plans from, so the pre-flight and the plan cannot
    disagree about a node. ``None`` when there is no transport, no connection,
    or an agent that predates the field.
    """
    from spark_pulse.agent import runtime as agent_runtime

    runtime = agent_runtime.current()
    if runtime is None:
        return None
    node_id = runtime.control_node_id if target.is_control_plane else target.id
    connection = runtime.hub.get(node_id) if node_id else None
    if connection is None:
        return None
    return discovery.fabric_from_facts(connection.facts, node_count=node_count)


@dataclass
class _Context:
    """Everything the checks need, resolved once for the whole run."""

    plan: dict[str, Any]
    targets: list[NodeTarget]
    facts: dict[str, _NodeFacts]
    image_rows: dict[str, dict[str, Any]]
    model_rows: dict[str, dict[str, Any]]
    hub_dir: str
    #: The image's size where any node holds it (the plan's, or the control
    #: node's copy) — 0 when nothing here knows it.
    image_bytes: int
    model_bytes: int
    wanted_digest: str = ""
    #: What a pull moves to each node that needs one, from the registry for
    #: that node's platform (#210). Preferred over :attr:`image_bytes`, which
    #: is a size on disk rather than a transfer.
    image_bytes_by_node: dict[str, int] = field(default_factory=dict)
    #: The planned model's ``config.json`` summary, or None when the catalogue
    #: does not have one. Read once rather than per node: it is the same
    #: document everywhere, and the read is a disk hit.
    model_config: dict[str, Any] | None = None

    @property
    def node_count(self) -> int:
        return max(1, int(self.plan.get("node_count") or 1))


# ── The checks ───────────────────────────────────────────────────────────────


def _check_reachability(target: NodeTarget, ctx: _Context) -> Check:
    """Can we reach the node's agent at all, and is that different from a bad answer?

    The two failures get different remedies because they are different
    problems: a node that is off needs power and a route, an agent that is too
    old to answer the pre-flight's questions needs updating — and must never
    read as a node whose docker is missing.
    """
    facts = ctx.facts[target.id]
    title = "Reachable"
    if facts.agent_outdated:
        return _check(
            CHECK_REACHABILITY,
            title,
            target,
            STATUS_WARN,
            f"the agent on {target.label} is too old to answer the "
            f"pre-flight's checks ({facts.unreachable_reason}); what it would "
            "say about the node is unknown",
            f"Update the agent on {target.label} (Nodes, then Update agent), "
            "then run the pre-flight again.",
            reachable=True,
            agent_outdated=True,
            state="unknown",
        )
    if not facts.reachable:
        return _check(
            CHECK_REACHABILITY,
            title,
            target,
            STATUS_FAIL,
            f"could not reach the agent on {target.label} "
            f"({target.address or 'no address'}): "
            f"{facts.unreachable_reason or 'no route or no credentials'}",
            f"Check that {target.label} is powered on and routable, and that "
            "its agent is running and connected (Nodes shows its state). A "
            "node that never enrolled needs onboarding first.",
            reachable=False,
        )
    return _check(
        CHECK_REACHABILITY,
        title,
        target,
        STATUS_PASS,
        (
            "this machine"
            if target.is_control_plane
            else f"reached {target.address} through its agent"
        ),
        reachable=True,
    )


#: The doctor's statuses, as this report's.
_RUNTIME_STATUS = {
    "ok": STATUS_PASS,
    "warn": STATUS_WARN,
    "broken": STATUS_FAIL,
    "unknown": STATUS_WARN,
}

#: Where each kind of runtime finding sits in this report. The daemon and the
#: GPU keep the ids they have always had, whatever the runtime.
_RUNTIME_CHECK_ID = {
    runtime_report.KIND_DAEMON: CHECK_DOCKER,
    runtime_report.KIND_GPU: CHECK_TOOLKIT,
}


def _check_runtime(target: NodeTarget, ctx: _Context) -> list[Check]:
    """The container runtime, as the run backend found it (#168).

    Docker, Podman, or a connected agent that reached no daemon: which checks
    apply is the backend's decision, from the runtime the node's agent
    reports. This only renders them.
    """
    if _on_mac(ctx.plan):
        return []
    report = ctx.facts[target.id].runtime
    if report is None:
        return [
            _check(
                CHECK_DOCKER,
                "Container runtime",
                target,
                STATUS_FAIL,
                f"could not ask {target.label} about its container runtime: "
                "node unreachable",
                "Fix reachability first; this check has nothing to say until then.",
            )
        ]
    return [
        _check(
            _RUNTIME_CHECK_ID.get(f.kind, f.check.replace("-", "_")),
            f.title,
            target,
            _RUNTIME_STATUS.get(f.status, STATUS_WARN),
            f.detail,
            f.remedy,
            runtime=report.runtime,
            **f.data,
        )
        for f in report.findings
    ]


def _check_gpu(target: NodeTarget, ctx: _Context) -> Check:
    """A GPU visible, and an honest answer about memory.

    On a DGX Spark ``nvidia-smi`` reports no GPU memory at all, because the GPU
    shares the host's unified pool. Believing the ``[N/A]`` as zero would fail
    a perfectly healthy node, so free memory comes from ``/proc/meminfo`` and a
    node is never failed for a figure ``nvidia-smi`` declined to give. The agent
    judges that (``gpu.reported`` · ``gpu.unified`` · ``gpu.unreported``);
    this words it.
    """
    facts = ctx.facts[target.id]
    title = "GPU"
    found = facts.findings("gpu")
    if not found:
        return _check(
            CHECK_GPU,
            title,
            target,
            STATUS_FAIL,
            f"could not ask {target.label} about its GPUs: node unreachable",
            "Fix reachability first.",
        )
    finding = found[0]
    if _on_mac(ctx.plan):
        return _check_mac_gpu(target, facts, finding)
    if finding.reason == "gpu.none":
        return _check(
            CHECK_GPU,
            title,
            target,
            STATUS_FAIL,
            f"nvidia-smi reported no GPU on {target.label}: "
            f"{finding.get('message') or 'no output'}",
            "The deployment asks for every GPU on the node, so it cannot "
            f"start here. On {target.label} run nvidia-smi: if the driver is "
            "missing install it, and if it is loaded but lists nothing, "
            "reboot after the driver install.",
            gpus=[],
        )

    names = ", ".join(f"{g['index']}: {g['name']}" for g in facts.gpus)
    count = len(facts.gpus)
    if finding.reason == "gpu.reported":
        free_bytes = int(finding.get("free_bytes") or 0)
        return _check(
            CHECK_GPU,
            title,
            target,
            STATUS_PASS,
            f"{count} GPU ({names}); {free_bytes / _GIB:.1f} GB free "
            "as reported by nvidia-smi",
            gpus=facts.gpus,
            free_bytes=free_bytes,
            memory_source="nvidia-smi",
        )
    if finding.reason == "gpu.unified":
        free_bytes = int(finding.get("free_bytes") or 0)
        return _check(
            CHECK_GPU,
            title,
            target,
            STATUS_PASS,
            f"{count} GPU ({names}); nvidia-smi reports no GPU "
            "memory on this hardware because the pool is unified, so "
            f"{free_bytes / _GIB:.1f} GB is the free figure from /proc/meminfo",
            gpus=facts.gpus,
            free_bytes=free_bytes,
            memory_source="meminfo",
        )
    return _check(
        CHECK_GPU,
        title,
        target,
        STATUS_WARN,
        f"{count} GPU ({names}); free memory is unavailable — "
        "nvidia-smi does not report it on this hardware and /proc/meminfo "
        f"could not be read on {target.label}",
        "Nothing is broken and the deploy can proceed. The figure stays "
        "unknown, so size gpu_memory_utilization from a recipe verified on "
        "this hardware rather than from a value copied from an x86 recipe "
        "(NVIDIA's own Spark recipes use 0.4 solo, 0.8-0.9 at two nodes).",
        gpus=facts.gpus,
        free_bytes=None,
        memory_source="unavailable",
    )


def _check_mac_gpu(
    target: NodeTarget, facts: _NodeFacts, finding: node_checks.Finding
) -> Check:
    """A Mac's GPU, whose memory is the Mac's. None found is no reason to stop:
    an engine then runs on the CPU, and an older agent does not look for one."""
    title = "GPU"
    free_bytes = facts.meminfo.get("MemAvailable")
    if finding.reason == "gpu.none" or not facts.gpus:
        return _check(
            CHECK_GPU,
            title,
            target,
            STATUS_WARN,
            f"the agent on {target.label} found no GPU",
            f"Update the agent on {target.label} if it is an older one. Without "
            "a GPU the engine runs on the CPU, which is slow.",
            gpus=[],
        )
    known = free_bytes is not None  # none free is a reading too
    name = ", ".join(g["name"] for g in facts.gpus)
    free = (
        f"{free_bytes / _GIB:.1f} GB of the Mac's memory is free"
        if known
        else "how much memory is free is unknown"
    )
    return _check(
        CHECK_GPU,
        title,
        target,
        STATUS_PASS if known else STATUS_WARN,
        f"{name}; {free}",
        gpus=facts.gpus,
        free_bytes=free_bytes,
        memory_source="host" if known else "unavailable",
    )


def _check_engine(target: NodeTarget, ctx: _Context) -> Check:
    """The engine's download on a Mac, which stands where an image would."""
    row = ctx.image_rows.get(target.id) or {}
    name = f"{ctx.plan.get('engine')}/{ctx.plan.get('variant')}"
    size = _image_bytes(target, ctx)
    title = "Engine"
    if row.get("matches"):
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_PASS,
            f"{name} is on {target.label}",
            pull_required=False,
        )
    unasked = row.get("error")
    if native_launch.is_system(ctx.plan.get("artifact")):
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_FAIL,
            (
                f"could not ask {target.label} whether it can run {name}: {unasked}"
                if unasked
                else f"{target.label} cannot run {name}: {row.get('reason')}"
            ),
            (
                f"Update the agent on {target.label} if it is an older one, then "
                "run the pre-flight again."
                if unasked
                else f"Put that right on {target.label}, then run the pre-flight "
                "again."
            ),
            pull_required=False,
        )
    return _check(
        CHECK_IMAGE,
        title,
        target,
        STATUS_WARN,
        (
            f"could not ask {target.label} whether it holds {name}: {unasked}"
            if unasked
            else f"{name} is not on {target.label}; {_bytes(size)} is "
            "downloaded before the run starts"
        ),
        (
            f"Update the agent on {target.label} if it is an older one, then run "
            "the pre-flight again."
            if unasked
            else f"Nothing to do: {target.label} downloads it when the run starts."
        ),
        delay_bytes=size,
        costs_time=True,
        pull_required=True,
    )


def _check_image(target: NodeTarget, ctx: _Context) -> Check:
    """The image the plan resolved, compared by digest with what the node has.

    A tag match is not enough: same tag, different digest is exactly the drift
    case, and it is why the deploy pins a digest at all. An absent image is a
    **warning** — the deploy will work, it just has to move tens of gigabytes
    first, which is a wait to budget for rather than a reason to stop.
    """
    if _on_mac(ctx.plan):
        return _check_engine(target, ctx)
    row = ctx.image_rows.get(target.id) or {}
    ref = str(ctx.plan.get("image_ref") or "")
    title = "Engine image"

    if row.get("error"):
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_WARN,
            f"could not ask {target.label} whether it holds {ref}: " f"{row['error']}",
            "Assume a pull. Fix the Docker check and re-run the pre-flight to "
            "find out for certain.",
            delay_bytes=_image_bytes(target, ctx),
            costs_time=True,
            ref=ref,
            pull_required=True,
        )
    if row.get("matches"):
        seen = row.get("digest") or row.get("image_id") or "the planned digest"
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_PASS,
            f"present at {seen}",
            ref=ref,
            pull_required=False,
            digest=row.get("digest", ""),
        )
    if row.get("present"):
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_WARN,
            f"{target.label} holds {ref} at "
            f"{row.get('digest') or row.get('image_id') or 'an unknown digest'}"
            f", but the plan pins {ctx.wanted_digest or 'a different digest'}; "
            f"{_transfer(target, ctx)}",
            (
                f"Digest drift, not a broken node; {target.label} pulls the "
                "pinned image from upstream on deploy."
                if _no_registry()
                else f"Digest drift, not a broken node. The deploy fetches the pinned "
                f"image; to do it ahead of time, copy it to {target.label} on "
                "the Engines page."
            ),
            delay_bytes=_image_bytes(target, ctx),
            costs_time=True,
            ref=ref,
            pull_required=True,
            digest=row.get("digest", ""),
        )
    unreachable = _upstream_unreachable(target, ref)
    if unreachable:
        # No registry keeps a copy and the node cannot reach the one upstream
        # is on: the pull is not slow, it cannot happen (#288).
        return _check(
            CHECK_IMAGE,
            title,
            target,
            STATUS_FAIL,
            f"{ref} is not on {target.label}, no image registry is kept, and "
            f"{target.label} cannot reach {unreachable}",
            "Give the node outbound access to that registry, or host an image "
            "registry (Settings, Containers) and seed it from a machine that "
            "can reach upstream.",
            ref=ref,
            pull_required=True,
        )
    return _check(
        CHECK_IMAGE,
        title,
        target,
        STATUS_WARN,
        f"{ref} is not on {target.label}; {_transfer(target, ctx)} "
        "before the container starts",
        (
            f"Not a failure, a wait: {target.label} pulls it from upstream "
            "before the container starts."
            if _no_registry()
            else "Not a failure, a wait. To do it ahead of time, copy the image to "
            f"{target.label} on the Engines page."
        ),
        delay_bytes=_image_bytes(target, ctx),
        costs_time=True,
        ref=ref,
        pull_required=True,
    )


def _check_model(target: NodeTarget, ctx: _Context) -> Check:
    """The weights, verified against the hub's own manifest on the node itself.

    Three states, because "the directory exists" was never an answer: a
    transfer that copied no symlinks, one that copied symlinks but no blobs and
    one that truncated every file all leave a directory behind.
    """
    row = ctx.model_rows.get(target.id) or {}
    model = str(ctx.plan.get("model") or "")
    title = "Model"

    if not model:
        return _check(
            CHECK_MODEL,
            title,
            target,
            STATUS_PASS,
            (
                "the model is part of macOS"
                if native_launch.is_system(ctx.plan.get("artifact"))
                else "the recipe names no model of its own; the command carries it"
            ),
            model="",
        )
    if row.get("error"):
        return _check(
            CHECK_MODEL,
            title,
            target,
            STATUS_FAIL,
            f"could not verify {model} on {target.label}: {row['error']}",
            "The verifier runs on the node with the node's own python. Check "
            f"that python3 exists on {target.label} and that "
            f"{ctx.hub_dir} is readable by the SSH login.",
            model=model,
        )

    state = str(row.get("state") or "absent")
    expected = int(row.get("bytes_expected") or 0)
    present = int(row.get("bytes_present") or 0)
    # Whether the deploy itself sends this node the model before it starts
    # anything (``backends/docker/replication``): the wait is the same, and
    # who has to do something about it is not.
    copied = bool(row.get("copied_by_deploy"))
    if state == "verified":
        return _check(
            CHECK_MODEL,
            title,
            target,
            STATUS_PASS,
            f"{model} verified against the manifest "
            f"({row.get('files_present') or 0} files, {_bytes(present)})",
            model=model,
            state=state,
        )
    if state == "partial":
        missing = list(row.get("missing") or [])
        named = ", ".join(missing[:3]) + ("…" if len(missing) > 3 else "")
        outstanding = max(expected - present, 0)
        return _check(
            CHECK_MODEL,
            title,
            target,
            STATUS_WARN,
            f"{model} is partial on {target.label}: {row.get('reason') or ''} "
            f"({row.get('missing_count') or len(missing)} missing"
            f"{', including ' + named if named else ''}); "
            f"{_bytes(outstanding)} outstanding"
            + ("; the deploy sends what is missing first" if copied else ""),
            (
                "A partial copy fails at load time, not at start, so the deploy "
                "finishes it before any rank starts: only what is missing is "
                "sent from the control node, and the node is verified against "
                "the manifest again. Replicate on the Models page does the same "
                "ahead of time."
                if copied
                else "A partial copy fails at load time, not at start, so finish it "
                "first: Replicate on the Models page sends only what is missing "
                "and verifies it on the node."
            ),
            delay_bytes=outstanding,
            costs_time=True,
            model=model,
            state=state,
            missing=missing[:20],
        )
    size = (
        _bytes(expected)
        if expected
        else "the weights, whose size nothing here can report yet"
    )
    if copied:
        return _check(
            CHECK_MODEL,
            title,
            target,
            STATUS_WARN,
            f"{model} is not on {target.label}; the deploy copies {size} from "
            "the control node before any rank starts",
            "Not a failure — a wait, and for a large model an hour-scale one. "
            "Nothing to do first: the deploy copies it over the fast link and "
            "verifies it on arrival, so the hub token never leaves the control "
            "plane, and the run reads as pulling until it has landed. To pay "
            "for it ahead of time, use Replicate on the Models page.",
            delay_bytes=expected,
            costs_time=True,
            model=model,
            state=state,
        )
    return _check(
        CHECK_MODEL,
        title,
        target,
        STATUS_WARN,
        f"{model} is not on {target.label}; {size} must be copied first",
        "Not a failure — a wait, and an hour-scale one. Replicate before "
        "deploying: Replicate on the Models page copies it from this node over "
        "the fast link and verifies it on arrival. When the control node has no "
        "copy either, download it here first on the Models page.",
        delay_bytes=expected,
        costs_time=True,
        model=model,
        state=state,
    )


def _check_ports(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Every port this deployment binds on *this* node, judged by its agent.

    Which ports those are, and which of them are fatal when taken, is
    :func:`_wanted_ports`; the agent reads the listening sockets and says
    ``ports.free`` · ``ports.bound`` · ``ports.bound_nonfatal``. This words it.
    """
    facts = ctx.facts[target.id]
    api_port = int(ctx.plan.get("port") or 0)
    if not _wanted_ports(target, ctx.plan, ctx.node_count):
        return []
    checks: list[Check] = []
    for finding in facts.findings("ports"):
        if finding.reason == "ports.unreadable":
            return [
                _check(
                    CHECK_PORTS,
                    "Ports",
                    target,
                    STATUS_WARN,
                    f"could not list listening ports on {target.label}: the "
                    "agent could not read /proc/net/tcp",
                    "Nothing answered for the node's listening sockets, so a "
                    "conflict would only surface at start.",
                    api_port=api_port,
                )
            ]
        port = int(finding.get("port") or 0)
        label = _PORT_LABELS.get(str(finding.get("role")), str(finding.get("role")))
        title = f"{label} {port}"
        if finding.reason == "ports.free":
            checks.append(
                _check(
                    CHECK_PORTS,
                    title,
                    target,
                    STATUS_PASS,
                    f"{port} is free on {target.label}",
                    port=port,
                    role=label,
                )
            )
        elif finding.reason == "ports.bound":
            # Where the number comes from is where it can be changed: the API
            # port is a plan parameter, the other two are the engine spec's.
            instead = (
                " or pick another API port with the port parameter"
                if label == "API port"
                else f" — the {label} comes from the engine spec, so changing "
                "it means a different engine variant"
            )
            checks.append(
                _check(
                    CHECK_PORTS,
                    title,
                    target,
                    STATUS_FAIL,
                    f"{port} is already bound on {target.label}",
                    f"The launch binds this port on {target.label} and will "
                    "fail. Find the holder there with "
                    f"sudo ss -ltnp 'sport = :{port}' and stop it{instead}.",
                    port=port,
                    role=label,
                )
            )
        else:
            checks.append(
                _check(
                    CHECK_PORTS,
                    title,
                    target,
                    STATUS_WARN,
                    f"{port} is bound on {target.label}, but at one node the "
                    "engine derives a file-based store and never binds its "
                    "rendezvous port",
                    "Nothing to do for this deployment. It would be fatal "
                    "above one node, so free it before adding a second node.",
                    port=port,
                    role=label,
                )
            )
    if not checks:
        return [
            _check(
                CHECK_PORTS,
                "Ports",
                target,
                STATUS_WARN,
                f"could not list listening ports on {target.label}: the agent "
                "returned no reading for them",
                "Nothing answered for the node's listening sockets, so a "
                "conflict would only surface at start.",
                api_port=api_port,
            )
        ]
    return checks


def _check_interfaces(target: NodeTarget, ctx: _Context) -> list[Check]:
    """That the interface names the plan will pin exist on the node.

    The two kinds of name fail in opposite ways, and both are worth catching.

    ``NCCL_SOCKET_IFNAME`` and ``GLOO_SOCKET_IFNAME`` are find-or-fail — NCCL's
    own selector says ``// Specified by user : find or fail`` and its callers
    turn an empty result into ``no socket interface found`` — so a wrong name
    is a launch that dies at the first collective with a message from inside
    NCCL. Loud, and at least legible.

    ``NCCL_IB_HCA`` is the quiet one. A selector matching no device leaves NCCL
    with zero IB devices, which disables the IB plugin and falls through to the
    socket transport at INFO level. The deployment comes up, serves, and runs
    at a fraction of the fabric's bandwidth with nothing in the log unless
    ``NCCL_DEBUG=INFO`` was set. That is precisely the failure a pre-flight is
    for.

    Only above one node, which is exactly the gate the engines apply. Which
    names are pinned is the control plane's to know (:func:`_pinned`); whether
    the devices exist, by prefix as NCCL matches them, is the agent's.
    """
    if ctx.node_count < 2:
        return []
    facts = ctx.facts[target.id]
    wanted_net, wanted_ib = _pinned(target, ctx.plan)
    if not wanted_net and not wanted_ib:
        return [
            _check(
                CHECK_INTERFACES,
                "Interfaces",
                target,
                STATUS_WARN,
                f"the plan pins no interface on {target.label}, so NCCL will "
                "choose one itself",
                "Autoselection picks the management link often enough to be a "
                "performance bug rather than a failure. Use "
                "Configure fabric on the Nodes page: it records the node's "
                "ports, so the plan can pin them.",
            )
        ]

    checks: list[Check] = []
    for finding in facts.findings("interfaces"):
        if finding.reason == "interfaces.unreadable":
            return [
                _check(
                    CHECK_INTERFACES,
                    "Interfaces",
                    target,
                    STATUS_WARN,
                    f"could not list interfaces on {target.label}",
                    "The names cannot be confirmed, and a wrong one aborts the "
                    "collective at launch. Check /sys/class/net is readable by "
                    "the agent's user.",
                )
            ]
        name = str(finding.get("interface"))
        if finding.reason == "interface.present":
            checks.append(
                _check(
                    CHECK_INTERFACES,
                    f"Interface {name}",
                    target,
                    STATUS_PASS,
                    f"{name} exists on {target.label}",
                    interface=name,
                )
            )
            continue
        checks.append(
            _check(
                CHECK_INTERFACES,
                f"Interface {name}",
                target,
                STATUS_FAIL,
                f"the plan pins {name} but {target.label} has no such device "
                f"in {finding.get('where')} (it has "
                f"{', '.join(finding.get('present', [])) or 'none'})",
                "A socket interface NCCL cannot find aborts the collective on "
                f"{target.label} rather than picking another link, and a RoCE "
                "device it cannot find is worse: NCCL disables its IB plugin "
                "and drops to TCP sockets without an error, so the deployment "
                "serves at a fraction of the bandwidth and nothing says why. "
                "Configure fabric on the Nodes page records the right names; ip -brief link and ls /sys/class/infiniband "
                "on the node list the real ones, and the two RoCE devices of "
                "one QSFP port sit on different subnets.",
                interface=name,
            )
        )
    if not facts.findings("interfaces"):
        return [
            _check(
                CHECK_INTERFACES,
                "Interfaces",
                target,
                STATUS_WARN,
                f"could not list interfaces on {target.label}: the agent "
                "returned no reading for them",
                "The names cannot be confirmed, and a wrong one aborts the "
                "collective at launch.",
            )
        ]
    return checks


def selector_names(value: str) -> set[str]:
    """The device names a NCCL selector list asks for, or none.

    ``NCCL_IB_HCA`` and ``NCCL_SOCKET_IFNAME`` share a small grammar that is
    not just a comma-separated list of names, and checking the raw tokens
    against ``/sys`` fails perfectly valid values:

    * a leading ``^`` makes the whole list an **exclusion**, so the entries
      name devices to avoid and "does this exist" is the wrong question —
      returns an empty set, which the caller reads as "nothing to check";
    * a leading ``=`` forces exact rather than prefix matching and is not part
      of any device name;
    * an entry may carry ``:port[:rail[:plane]]``, none of which appears in
      ``/sys/class/infiniband``.

    Prefix matching itself is left alone: we render whole names, and an
    operator who writes ``mlx5`` meaning "every mlx5 device" gets no check
    rather than a wrong one — see the caller.
    """
    text = value.strip()
    if not text or text.startswith("^"):
        return set()
    if text.startswith("="):
        text = text[1:]
    names: set[str] = set()
    for entry in text.split(","):
        name = entry.strip().lstrip("=").split(":", 1)[0].strip()
        if name:
            names.add(name)
    return names


def _pinned(target: NodeTarget, plan: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The netdev and InfiniBand names this node's rank will be pinned to.

    The rendered rank is the authority when it carries them; the registry
    record is the fallback, because that is what the eager resolution reads
    when a plan is built for real nodes.
    """
    netdevs: set[str] = set()
    ibdevs: set[str] = set()
    for rank in plan.get("ranks") or []:
        if int(rank.get("node_rank", -1)) not in target.ranks:
            continue
        env = rank.get("env") or {}
        for key in ("NCCL_SOCKET_IFNAME", "GLOO_SOCKET_IFNAME"):
            value = str(env.get(key) or "").strip()
            if value and value != "lo":
                netdevs.update(selector_names(value))
        ibdevs.update(selector_names(str(env.get("NCCL_IB_HCA") or "")))
    if not netdevs and target.ethernet_interface:
        netdevs.add(target.ethernet_interface)
    if not ibdevs:
        ibdevs.update(target.infiniband_interfaces)
    return netdevs, ibdevs


def _pinned_interfaces(target: NodeTarget, ctx: _Context) -> tuple[set[str], set[str]]:
    """:func:`_pinned` for the plan this run is judging."""
    return _pinned(target, ctx.plan)


def _check_fabric(target: NodeTarget, ctx: _Context) -> list[Check]:
    """That the node's CX7 cabling matches what the launch was configured for.

    Everything here is upstream's ``detect_interfaces`` applied to a *peer*
    rather than to the machine running the launcher. ``launch-cluster.sh``
    reads the head's interfaces and hands the same ``ETH_IF``/``IB_IF`` to
    every node (line 963-966), which is right only while every Spark is
    cabled identically; asking each node itself is how a mismatch becomes a
    sentence instead of a collective that aborts at rank two.

    The status follows what the reference itself does. Where
    ``autodiscover.sh`` ``return 1``s — a twin with no address, two links on
    one subnet, a port count that is neither two nor four — this fails. Where
    upstream silently does the right thing and we might not have, it warns and
    names the value to set.
    """
    if ctx.node_count < 2:
        return []
    facts = ctx.facts[target.id]
    fabric = facts.fabric
    if fabric is None or not fabric.ports:
        # No ConnectX at all. Upstream refuses here because it has nowhere to
        # get ETH_IF from; we take the names from the registry, so a fabricless
        # cluster runs over sockets — slowly, and worth saying so.
        return [
            _check(
                CHECK_FABRIC,
                "Fabric",
                target,
                STATUS_WARN,
                f"{target.label} reports no ConnectX ports, so there is no "
                "RDMA fabric to use",
                "NCCL falls back to sockets over the management link, which "
                "works and is far slower. Check that the CX7 is present and "
                "its links are up: ibdev2netdev on the node.",
            )
        ]

    checks: list[Check] = []
    for problem in fabric.errors:
        checks.append(
            _check(
                CHECK_FABRIC,
                "Fabric",
                target,
                STATUS_FAIL,
                f"{target.label}: {problem}",
                "This is one of the conditions NVIDIA's own autodiscovery "
                "refuses to run past. Fix the netplan profile on the node "
                "(/etc/netplan/40-cx7.yaml, then sudo netplan apply) and "
                "re-run the pre-flight.",
                fabric_mode=fabric.mode,
            )
        )
    for note in fabric.warnings:
        checks.append(
            _check(
                CHECK_FABRIC,
                "Fabric",
                target,
                STATUS_WARN,
                f"{target.label}: {note}",
                "Upstream accepts this and says the same thing; it is a "
                "performance note rather than a fault.",
                fabric_mode=fabric.mode,
            )
        )

    pinned_hcas, pinned_env = _pinned_fabric(target, ctx)

    # The twin rule. One QSFP port is two RoCE devices sharing a PCIe x4 pair,
    # and NCCL reaches full bandwidth only when told both.
    for hca in sorted(pinned_hcas):
        twins = fabric.twins_of(hca)
        if not twins:
            continue
        missing = [name for name in twins if name not in pinned_hcas]
        if not missing:
            continue
        checks.append(
            _check(
                CHECK_FABRIC,
                "RoCE twins",
                target,
                STATUS_WARN,
                f"the plan pins {hca} on {target.label} but not its twin "
                f"{', '.join(missing)}, which shares the same QSFP port",
                "Each port is limited to a PCIe 5.0 x4 link, so one device "
                "carries about half the port's bandwidth. Name both: "
                f"NCCL_IB_HCA={','.join(twins)}. Configure fabric on the "
                "Nodes page records both.",
                interface=hca,
            )
        )

    # Mesh cabling decides three NCCL settings that a single cable must not
    # get, and that a mesh cannot do without.
    wanted_mesh = dict(discovery.MESH_NCCL_ENV) if fabric.is_mesh else {}
    if fabric.mode:
        wrong = {
            key: value
            for key, value in wanted_mesh.items()
            if pinned_env.get(key) != value
        }
        stray = (
            [key for key in discovery.MESH_NCCL_ENV if key in pinned_env]
            if (not fabric.is_mesh)
            else []
        )
        if wrong:
            checks.append(
                _check(
                    CHECK_FABRIC,
                    "Mesh settings",
                    target,
                    STATUS_WARN,
                    f"{target.label} is cabled as the switchless mesh (four "
                    "CX7 ports up) but the launch does not carry "
                    f"{', '.join(sorted(wrong))}",
                    "A mesh puts each link pair on its own subnet, so NCCL "
                    "needs subnet-aware routing and no NIC merging: "
                    + ", ".join(f"{k}={v}" for k, v in sorted(wrong.items()))
                    + ". Configure fabric on the Nodes page records the mesh, and the "
                    "plan then sets them.",
                    fabric_mode=fabric.mode,
                )
            )
        elif stray:
            checks.append(
                _check(
                    CHECK_FABRIC,
                    "Mesh settings",
                    target,
                    STATUS_WARN,
                    f"{target.label} is on a single cable but the launch "
                    f"carries the mesh-only settings {', '.join(sorted(stray))}",
                    "Those three exist to route a ring whose link pairs sit "
                    "on different subnets. Configure fabric on the "
                    "Nodes page records the cabling as it is now.",
                    fabric_mode=fabric.mode,
                )
            )

    if not checks:
        shape = (
            "mesh"
            if fabric.is_mesh
            else (
                "both cables"
                if fabric.mode == discovery.FABRIC_DUAL
                else "single cable"
            )
        )
        checks.append(
            _check(
                CHECK_FABRIC,
                "Fabric",
                target,
                STATUS_PASS,
                f"{len(fabric.up_ports)} CX7 port(s) up on {target.label} "
                f"({shape}); {fabric.ib_hca_value or 'no RoCE device'} on "
                f"{fabric.ethernet or 'no management link'}",
                fabric_mode=fabric.mode,
            )
        )
    return checks


def _pinned_fabric(
    target: NodeTarget, ctx: _Context
) -> tuple[set[str], dict[str, str]]:
    """The RoCE devices and the NCCL environment this node's rank will carry."""
    hcas: set[str] = set()
    env: dict[str, str] = {}
    for rank in ctx.plan.get("ranks") or []:
        if int(rank.get("node_rank", -1)) not in target.ranks:
            continue
        rank_env = rank.get("env") or {}
        env.update({str(k): str(v) for k, v in rank_env.items()})
        hcas.update(selector_names(str(rank_env.get("NCCL_IB_HCA") or "")))
    if not hcas:
        hcas.update(target.infiniband_interfaces)
    return hcas, env


def _check_disk(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Room for the image and for the weights, on the filesystems that hold them.

    Grouped by mount point, because a node with one big filesystem needs room
    for both at once and a node with two needs each separately — and reporting
    the wrong one of those is how a deploy dies at 94%. The agent measures and
    judges (``disk.fits`` · ``disk.short`` · ``disk.nothing_to_write`` ·
    ``disk.unmeasured``) from the bytes this run has to land and the headroom
    sent with them; the unsized-model case needs no reading and stays here.
    """
    facts = ctx.facts[target.id]
    words = _DISK_WHAT | ({"image": "the engine"} if _on_mac(ctx.plan) else {})
    image_needed = _needed_image_bytes(target, ctx)
    model_needed = _needed_model_bytes(target, ctx)
    unsized = _model_unsized(target, ctx)

    if unsized:
        return [
            _check(
                CHECK_DISK,
                "Disk",
                target,
                STATUS_WARN,
                f"{ctx.plan.get('model')} has to be copied to {target.label} "
                "and nothing here knows how big it is, so headroom cannot be "
                "judged",
                "The size is known once this control plane holds a verified "
                "copy. Download it here first, then re-run the pre-flight — "
                "or check free space on the node by hand, because a transfer "
                "that fills the disk leaves a partial copy to clean up.",
                mount="",
            )
        ]

    found = facts.disk or []
    if not found:
        if not image_needed and not model_needed:
            return [
                _check(
                    CHECK_DISK,
                    "Disk",
                    target,
                    STATUS_PASS,
                    f"nothing has to be written on {target.label}",
                )
            ]
        return [
            _check(
                CHECK_DISK,
                "Disk",
                target,
                STATUS_WARN,
                f"could not measure free space on {target.label}, and "
                f"{_bytes(image_needed + model_needed)} has to land there",
                "The agent could not read the filesystem. Check free space by "
                "hand before deploying: a transfer that fills the disk leaves "
                "a partial copy behind that has to be cleaned up.",
            )
        ]

    checks: list[Check] = []
    for finding in found:
        if finding.reason == "disk.unmeasured":
            role = str(finding.get("role"))
            checks.append(
                _check(
                    CHECK_DISK,
                    "Disk",
                    target,
                    STATUS_WARN,
                    f"could not measure free space for {words.get(role, role)} "
                    f"on {target.label}"
                    + (f" ({finding.subject})" if finding.subject else "")
                    + f", and {_bytes(int(finding.get('need_bytes') or 0))} "
                    "has to land there",
                    "The agent could not read the filesystem, or does not know "
                    "where the runtime keeps images. Check free space by hand "
                    "before deploying: a transfer that fills the disk leaves a "
                    "partial copy behind that has to be cleaned up.",
                    role=role,
                )
            )
            continue
        if finding.reason == "disk.nothing_to_write":
            checks.append(
                _check(
                    CHECK_DISK,
                    "Disk",
                    target,
                    STATUS_PASS,
                    f"nothing has to be written on {target.label}",
                )
            )
            continue
        mount = str(finding.get("mount"))
        available = int(finding.get("available_bytes") or 0)
        need = int(finding.get("needed_bytes") or 0)
        what = " and ".join(words.get(role, role) for role in finding.get("for", []))
        title = f"Disk on {mount}"
        if finding.reason == "disk.fits":
            checks.append(
                _check(
                    CHECK_DISK,
                    title,
                    target,
                    STATUS_PASS,
                    f"{_bytes(available)} free on {mount}, {_bytes(need)} "
                    f"needed for {what}",
                    mount=mount,
                    available_bytes=available,
                    needed_bytes=need,
                )
            )
            continue
        checks.append(
            _check(
                CHECK_DISK,
                title,
                target,
                STATUS_FAIL,
                f"{mount} on {target.label} has {_bytes(available)} free but "
                f"{what} needs about {_bytes(need)} "
                f"({int(finding.get('headroom_percent') or 0)}% over the "
                "payload, because an image unpacks as well as downloads)",
                f"Free space on {target.label} before deploying: "
                "docker image prune -a removes engine images nothing runs, "
                "and Delete on the Models page removes weights nothing uses.",
                mount=mount,
                available_bytes=available,
                needed_bytes=need,
            )
        )
    return checks


#: What each byte-landing role is called in a sentence.
_DISK_WHAT = {"image": "the engine image", "weights": "the weights"}


def _needed_image_bytes(target: NodeTarget, ctx: _Context) -> int:
    row = ctx.image_rows.get(target.id) or {}
    return 0 if row.get("matches") else _image_bytes(target, ctx)


def _image_bytes(target: NodeTarget, ctx: _Context) -> int:
    """What pulling the image moves to ``target``; 0 when nothing knows."""
    return ctx.image_bytes_by_node.get(target.id) or ctx.image_bytes


def _transfer(target: NodeTarget, ctx: _Context) -> str:
    """The transfer phrase: about how much will move, or that nobody knows.

    The pre-flight once printed an assumed 25 GB here for every image it
    could not size, which read as an estimate and was off by an order of
    magnitude for the lab's llama.cpp image (#210)."""
    if _no_registry():
        return f"{target.label} pulls it from upstream"
    size = _image_bytes(target, ctx)
    if size:
        return f"about {_bytes(size)} will transfer"
    return "a pull of unknown size is needed"


#: Hosts that are Docker Hub: an image with no host (`vllm/vllm-openai`) is
#: pulled from there, and the daemon talks to `registry-1.docker.io`.
_DOCKER_HUB_ALIASES = (
    "",
    "docker.io",
    "index.docker.io",
    "registry-1.docker.io",
    "registry.hub.docker.com",
    "hub.docker.com",
)


def _canonical_registry(host: str) -> str:
    host = (host or "").strip().lower()
    return "docker.io" if host in _DOCKER_HUB_ALIASES else host


def _upstream_unreachable(target: NodeTarget, ref: str) -> str:
    """The registry host this node reports it cannot reach (as the node names
    it), when none is kept. Display only: its one caller puts it in a message,
    so the node's spelling is returned and the canonical form just compares.

    Only with no registry (``image_registry.host: off``, or a control-only
    plane): then every pull is the node's own, from upstream. "" when a
    registry exists, the node reports the registry reachable, or it has not
    said, because unknown is not a block.
    """
    if not _no_registry():
        return ""
    try:
        payload = tools.outbound.reach_payload(
            tools.node_facts.facts_for(target.id),
            received_age=tools.node_facts.facts_age(target.id),
        )
    except Exception as exc:  # noqa: BLE001 - a node's facts are best effort
        logger.debug("no outbound facts for %s: %s", target.id, exc)
        return ""
    # Only the registry this image comes from matters: a node that cannot
    # reach docker.io pulls from ghcr.io perfectly well.
    wanted = _canonical_registry(
        tools.registry.registry_host(tools.registry.split_ref(ref)[0])
    )
    for entry in payload.get("registries") or []:
        host = str(entry.get("host") or "")
        bare = host.split("//", 1)[-1].rstrip("/").lower()
        if not bare:
            continue  # an entry with no host is not Docker Hub
        if entry.get("state") == "unreachable" and _canonical_registry(bare) == wanted:
            # The canonical form only decides the match; the node's own name
            # for the host is what the operator reads.
            return bare
    return ""


def _no_registry() -> bool:
    """Control-only keeps no image registry: nodes pull from upstream (#279)."""
    return bool(tools.registry.unavailable_reason())


def _needed_model_bytes(target: NodeTarget, ctx: _Context) -> int:
    row = ctx.model_rows.get(target.id) or {}
    if str(row.get("state") or "") == "verified":
        return 0
    expected = int(row.get("bytes_expected") or 0)
    present = int(row.get("bytes_present") or 0)
    return max(expected - present, 0)


def _model_unsized(target: NodeTarget, ctx: _Context) -> bool:
    """Whether weights have to land here and nothing can say how many bytes.

    Reported rather than guessed. A headroom check against an invented figure
    passes for a reason that has nothing to do with the disk.
    """
    if not ctx.plan.get("model"):
        return False
    row = ctx.model_rows.get(target.id) or {}
    if row.get("error") or str(row.get("state") or "") == "verified":
        return False
    return not int(row.get("bytes_expected") or 0)


#: The check functions, in report order. Each returns one check or several.
def _check_vram(target: NodeTarget, ctx: _Context) -> Check | list[Check]:
    """Will the model and its KV cache fit in what this node has free?

    The failure this exists to catch does not look like a failure until it is
    far too late: the image pulls, the container starts, the weights load for
    several minutes and *then* the allocator dies. What the operator reads is
    a traceback about a failed allocation, not "48 GB of KV cache does not fit
    in 30 GB", and the context length that caused it is nowhere in the
    message.

    Two things make this cheap to do here. The weights have already been
    measured on this node by the hub-cache verifier :func:`_check_model` runs,
    and the free memory has already been resolved by :func:`_check_gpu` —
    including the DGX Spark case where ``nvidia-smi`` reports nothing and the
    figure comes from ``/proc/meminfo``. All that is left is arithmetic.

    Only "will not fit" is amber. It warns rather than fails because the
    estimate is an estimate — it cannot know what the engine will do with
    ``gpu_memory_utilization``, whether a quantised cache is in play, or how
    much the runtime really reserves — and a check that blocked a deploy on
    arithmetic this soft would be turned off, which is worse than advisory.
    And "could not tell" is not amber at all: a model that has not been
    downloaded yet has no measured weights and often no cached config, so an
    advisory there would appear on the majority of pre-flights and teach
    operators to skim past the one that means something. It still says, in
    full, what it could not work out and why — as a passing check whose text
    is worth reading, not as an alarm.

    It is not the only memory signal any more. On a node another run already
    shares, :func:`_check_memory_budget` judges the claim against what the
    others hold — and that one blocks, because it is the engine's own startup
    refusal run early. When it does, this line is dropped from the node's
    report rather than left to say something softer underneath it.
    """
    title = "GPU memory"
    plan = ctx.plan
    if _on_mac(plan):
        return []  # one line says it all: _check_mac_memory
    model = str(plan.get("model") or "")

    if not model:
        return _check(
            CHECK_VRAM,
            title,
            target,
            STATUS_PASS,
            "the recipe names no model of its own, so there is nothing to size",
        )

    estimate, workload = _vram_estimate(target, ctx)
    detail = estimate.to_dict()
    detail["max_model_len"] = workload.max_model_len

    inside = _check_inside_fraction(target, ctx, estimate, workload, detail)
    if inside is not None:
        return inside

    if estimate.fits is None:
        # Say which half is missing. "Could not estimate" with no reason is a
        # line an operator cannot act on and will stop reading.
        why = "; ".join(estimate.unknowns) or (
            "this node did not report how much memory is free"
        )
        return _check(
            CHECK_VRAM,
            title,
            target,
            STATUS_PASS,
            f"could not work out whether {model} fits on {target.label}: {why}",
            **detail,
        )

    need = _bytes(estimate.total_bytes)
    have = _bytes(estimate.available_bytes)
    kv = _bytes(estimate.kv_share_bytes)
    context = workload.max_model_len

    if estimate.fits:
        return _check(
            CHECK_VRAM,
            title,
            target,
            STATUS_PASS,
            f"{model} needs about {need} on {target.label} "
            f"({kv} of that is KV cache at {context:,} tokens) "
            f"and {have} is free",
            **detail,
        )

    fit = vram.context_that_fits(
        _vram_shape(target, ctx), workload, estimate.available_bytes
    )
    detail["max_model_len_fit"] = fit
    shorter = (
        f" At about {fit:,} tokens it would fit in what is free."
        if fit and context and fit < context
        else ""
    )
    return _check(
        CHECK_VRAM,
        title,
        target,
        STATUS_WARN,
        f"{model} looks too big for {target.label}: about {need} needed "
        f"({kv} of it KV cache at {context:,} tokens) against {have} free",
        "This is an estimate, not a refusal — the engine may still fit it. "
        "The KV cache is what scales, linearly, with both max_model_len and "
        "max_num_seqs, so halving either roughly halves that half. Raising "
        f"tensor_parallel shards the weights and the cache across more nodes."
        f"{shorter}",
        **detail,
    )


#: The engines that share a model's attention heads out evenly.
_SPLITS_HEADS = ("vllm", "sglang")


def _check_split(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Can the model be shared by this many ranks? Said once, on the first node.

    Nothing is reported when the run is not split or the config is not known.
    """
    if not ctx.targets or target.id != ctx.targets[0].id:
        return []
    if str(ctx.plan.get("engine") or "").split("/")[0] not in _SPLITS_HEADS:
        return []
    shape = vram.shape_from_config(ctx.model_config)
    workload = _workload_from_plan(ctx.plan, ctx.model_config)
    width = max(int(workload.tensor_parallel or 1), 1)
    if vram.splits(shape, width) is not False:
        return []
    ranks = width * max(int(workload.pipeline_parallel or 1), 1)
    other = vram.shape_for_nodes(shape, ranks)
    heads = f"{shape.num_heads} attention heads"
    if shape.num_kv_heads and shape.num_kv_heads != shape.num_heads:
        heads += f" and {shape.num_kv_heads} key/value heads"
    detail: dict[str, Any] = {"tensor_parallel": width}
    remedy = "Deploy on another number of nodes."
    if other is not None:
        detail["suggest_tensor_parallel"], detail["suggest_pipeline_parallel"] = other
        remedy = (
            f"On {ranks} nodes, use tensor parallel {other[0]} and pipeline "
            f"parallel {other[1]}, or deploy on another number of nodes."
        )
    return [
        _check(
            CHECK_SPLIT,
            "Model split",
            target,
            STATUS_FAIL,
            f"{ctx.plan.get('model')} has {heads}, which {width} nodes cannot "
            "share evenly, so the engine would stop while loading",
            remedy,
            **detail,
        )
    ]


def _node_total_bytes(target: NodeTarget, ctx: _Context) -> int | None:
    """The node's total memory: the planner's budget figure, else meminfo's."""
    entry = _budget_for(target, ctx) or {}
    total = _int_or_none(entry.get("total_bytes"))
    if total:
        return total
    facts = ctx.facts.get(target.id)
    reported = [g for g in (facts.gpus if facts else []) if g.get("memory_total_mib")]
    if reported:
        return int(reported[0]["memory_total_mib"]) * 1024 * 1024
    value = facts.meminfo.get("MemTotal") if facts else None
    return int(value) if value else None


def _check_inside_fraction(
    target: NodeTarget,
    ctx: _Context,
    estimate: vram.VramEstimate,
    workload: vram.Workload,
    detail: dict[str, Any],
) -> Check | None:
    """Does the model fit inside the fraction this run takes?

    For an engine that takes a fraction, *that* is the budget the model has
    to live in, not what is free: vLLM sizes its KV cache from what is left
    of ``gpu_memory_utilization × total`` after the weights, and refuses with
    "No available memory for the cache blocks" — or a ``max_model_len``
    larger than the cache holds — after the pull and the load. ``None`` when
    the run takes no fraction or the figures to judge it are missing, which
    leaves the free-memory comparison to answer.
    """
    fraction = ctx.plan.get("gpu_memory_utilization")
    total = _node_total_bytes(target, ctx)
    need = estimate.total_bytes
    if not isinstance(fraction, (int, float)) or not total or not need:
        return None
    fraction = float(fraction)
    budget = int(fraction * total)
    entry = _budget_for(target, ctx) or {}
    max_fraction = entry.get("max_fraction")
    smallest = vram.min_fraction(need, total)
    fit = vram.context_that_fits(_vram_shape(target, ctx), workload, budget)
    detail.update(
        fraction=fraction,
        fraction_bytes=budget,
        min_fraction=smallest,
        max_fraction=max_fraction,
        max_model_len_fit=fit,
    )
    model = str(ctx.plan.get("model") or "")
    context = workload.max_model_len
    kv = _bytes(estimate.kv_share_bytes)
    if need <= budget:
        return _check(
            CHECK_VRAM,
            "GPU memory",
            target,
            STATUS_PASS,
            f"{model} needs about {_bytes(need)} ({kv} of it KV cache at "
            f"{context:,} tokens) and its {fraction:.2f} of {target.label} is "
            f"{_bytes(budget)}",
            **detail,
        )
    ways: list[str] = []
    if smallest is not None and (
        max_fraction is None or smallest <= float(max_fraction)
    ):
        ways.append(f"raise gpu_memory_utilization to {smallest:.2f}")
    if fit and context and fit < context:
        ways.append(f"lower max_model_len to {fit:,}")
    if not ways:
        ways.append("stop a run on this node to make room, or lower max_num_seqs")
    return _check(
        CHECK_VRAM,
        "GPU memory",
        target,
        STATUS_WARN,
        f"{model} needs about {_bytes(need)} ({kv} of it KV cache at "
        f"{context:,} tokens) but its {fraction:.2f} of {target.label} is "
        f"{_bytes(budget)}",
        "This is an estimate; the engine refuses with no room for its cache "
        f"when it is right. To fit: {' or '.join(ways)}.",
        **detail,
    )


def _vram_shape(target: NodeTarget, ctx: _Context) -> vram.ModelShape:
    """The model's shape with the weights as measured on this node."""
    row = ctx.model_rows.get(target.id) or {}
    return vram.shape_from_config(
        ctx.model_config, weight_bytes=_int_or_none(row.get("bytes_expected"))
    )


def _vram_estimate(
    target: NodeTarget, ctx: _Context
) -> tuple[vram.VramEstimate, vram.Workload]:
    """The weights-plus-KV estimate for this node, and the workload behind it."""
    facts = ctx.facts[target.id]
    row = ctx.model_rows.get(target.id) or {}
    # The weights as they are on this node, not as the catalogue remembers
    # them: a half-transferred snapshot is exactly the case a fit estimate
    # must not silently round up into "fits".
    weight_bytes = _int_or_none(row.get("bytes_expected"))
    config = ctx.model_config
    shape = vram.shape_from_config(config, weight_bytes=weight_bytes)
    workload = _workload_from_plan(ctx.plan, config)
    available = _available_bytes(facts)
    return vram.estimate(shape, workload, available_bytes=available), workload


def _gib(value: int | float | None) -> str:
    """A memory figure the way the engine's own refusal states it."""
    return f"{(value or 0) / _GIB:.1f} GiB"


def _holder_text(holder: dict[str, Any]) -> str:
    """One co-tenant's claim, in the fewest words that say where it came from."""
    name = f"run {holder.get('name') or holder.get('id')}"
    if holder.get("bytes") is None:
        return f"{name} (unknown: {holder.get('reason') or 'not reported'})"
    source = holder.get("source")
    if source == "observed":
        return f"{name} holds up to {_gib(holder['bytes'])} (seen before)"
    if source == "fraction" and holder.get("fraction") is not None:
        return f"{name} holds {holder['fraction']:.2f} ({_gib(holder['bytes'])})"
    if holder.get("fraction") is not None:
        return (
            f"{name} holds {_gib(holder['bytes'])}, more than its "
            f"{holder['fraction']:.2f} (measured)"
        )
    return f"{name} holds {_gib(holder['bytes'])} (measured)"


#: Memory nobody of ours accounts for is named once it is this large; below
#: it, it is the noise a running kernel makes.
_UNATTRIBUTED_NAMED_BYTES = 2 * _GIB


def _held_text(entry: dict[str, Any]) -> str:
    """Every holder on the node, the ones outside any run included."""
    parts = [_holder_text(h) for h in entry.get("holders") or []]
    outside = entry.get("unattributed_bytes")
    if isinstance(outside, int) and outside >= _UNATTRIBUTED_NAMED_BYTES:
        parts.append(f"{_gib(outside)} is held outside any run")
    return "; ".join(parts)


def _budget_for(target: NodeTarget, ctx: _Context) -> dict[str, Any] | None:
    """The plan's memory budget entry for this node, if it planned one."""
    key = "" if target.is_control_plane else target.address
    for entry in ctx.plan.get("memory_budget") or []:
        if isinstance(entry, dict) and str(entry.get("key") or "") == key:
            return entry
    return None


def _check_memory_budget(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Does this run fit beside the runs already on the node?

    The planner did the accounting (``memory_budget`` on the plan, one entry
    per node: who is there, what each claims, what is left); this is where it
    becomes a verdict. Over budget **fails**, unlike the estimate after it,
    because this is not arithmetic about a model the engine may still squeeze
    in — it is the engine's own startup check, run early. vLLM compares its
    fraction of the node's *total* with what is *free* and refuses with
    "Free memory on device … is less than desired GPU memory utilization",
    but only after the pull and the wait; refusing here costs neither.

    A co-tenant whose claim could not be determined makes the budget
    incomplete, and that is a warning, not a pass: the line says which run is
    unknown and why. A node nobody else is on gets no line at all — alone,
    a run is judged by the engine itself, exactly as before.
    """
    entry = _budget_for(target, ctx)
    if _on_mac(ctx.plan):
        return _check_mac_memory(target, ctx, entry)
    holders = list((entry or {}).get("holders") or [])
    if entry is None:
        return []
    title = "Shared memory"
    detail = {"budget": entry}
    if not holders:
        # Nobody of ours is here, so only the node's own free figure can say
        # no — and when it does, the engine would have said it after the pull.
        if entry.get("fits") is not False:
            return []
        claim = int(entry.get("claim_bytes") or 0)
        left = int(entry.get("left_bytes") or 0)
        outside = _held_text(entry) or "no run of ours is on it"
        if entry.get("claim_fraction") is None:
            # An engine that maps no fraction (an image or video server, among
            # others) has nothing to lower: its claim is what a run of the
            # same thing was seen holding, and the way down is another model.
            return [
                _check(
                    CHECK_MEMORY,
                    title,
                    target,
                    STATUS_FAIL,
                    f"{outside}; {_gib(left)} is free and "
                    + (
                        f"the recipe says a run of this takes {_gib(claim)}"
                        if entry.get("claim_source") == "recipe"
                        else f"a run of this was seen holding {_gib(claim)}"
                    ),
                    "Free the memory on the node — a download, a container "
                    "started by hand, the desktop — or run a smaller or more "
                    "tightly quantised build of the model. This engine takes "
                    "no memory fraction to lower.",
                    **detail,
                )
            ]
        return [
            _check(
                CHECK_MEMORY,
                title,
                target,
                STATUS_FAIL,
                f"{outside}; {_gib(left)} is free and this run asks " f"{_gib(claim)}",
                "Free the memory on the node — a download, a container "
                "started by hand, the desktop — or lower "
                f"gpu_memory_utilization to {float(entry.get('max_fraction') or 0):.2f}"
                " or less.",
                **detail,
            )
        ]
    held = _held_text(entry)
    if not entry.get("total_bytes"):
        return [
            _check(
                CHECK_MEMORY,
                title,
                target,
                STATUS_WARN,
                f"{held}; "
                f"{entry.get('reason') or 'the node reported no total memory'}",
                "The budget could not be completed. Check the node's agent, or "
                "stop the run beside this one before deploying.",
                **detail,
            )
        ]

    left = int(entry.get("left_bytes") or 0)
    max_fraction = float(entry.get("max_fraction") or 0)
    claim_fraction = entry.get("claim_fraction")
    claim = entry.get("claim_bytes")
    estimated = False
    if claim is None:
        # An engine that takes no fraction claims what it will allocate, and
        # the weights-plus-KV estimate is the one figure there is for that.
        estimate, _workload = _vram_estimate(target, ctx)
        if estimate.total_bytes:
            claim = int(estimate.total_bytes)
            estimated = True

    # Where a no-fraction run's figure came from, so a refusal can be checked.
    said = {
        "recipe": " (what its recipe says it takes)",
        "observed": " (what a run of it was seen holding)",
    }.get(str(entry.get("claim_source") or ""), "")
    if claim is not None and claim > left:
        if claim_fraction is not None:
            observed = (
                f"{held}; at most {max_fraction:.2f} is left and this run "
                f"asks {float(claim_fraction):.2f} ({_gib(claim)})"
            )
            remedy = (
                f"Lower gpu_memory_utilization to {max_fraction:.2f} or less, "
                "or stop a run on this node."
            )
        else:
            observed = (
                f"{held}; {_gib(left)} is left and this run needs about "
                f"{_gib(claim)}{said}"
            )
            # A context length and a batch are a language model's knobs; a
            # run that serves pictures or video has neither.
            remedy = (
                "Lower max_model_len or max_num_seqs, or stop a run on this node."
                if str(ctx.plan.get("serves") or "chat")
                in ("chat", "embedding", "transcription", "decision")
                else "Stop a run on this node, or run a smaller or more tightly "
                "quantised build of the model."
            )
        return [
            _check(CHECK_MEMORY, title, target, STATUS_FAIL, observed, remedy, **detail)
        ]

    unknown = [h for h in holders if h.get("bytes") is None]
    if unknown or claim is None:
        missing = (
            "this run's own claim is unknown"
            if claim is None
            else f"{len(unknown)} run(s) could not be sized"
        )
        return [
            _check(
                CHECK_MEMORY,
                title,
                target,
                STATUS_WARN,
                f"{held}; {_gib(left)} is left on the known claims, but {missing}",
                (
                    "The budget is incomplete, so the engine's own startup check "
                    "decides. Check the node's agent, or keep "
                    "gpu_memory_utilization well under the known room."
                    if unknown or claim_fraction is not None
                    # Every co-tenant is sized and only this run is not: its
                    # engine maps no fraction and nothing could estimate it.
                    else "No run of this has been measured yet and its engine "
                    "takes no memory fraction, so there is nothing to judge it "
                    "by: the first run is the measurement, and the next plan "
                    "of it is held to what that run was seen holding."
                ),
                **detail,
            )
        ]

    asks = (
        f"{float(claim_fraction):.2f} ({_gib(claim)})"
        if claim_fraction is not None
        else f"about {_gib(claim)}{' (estimated)' if estimated else said}"
    )
    # Whether the model fits *inside* the fraction is the GPU memory line's
    # question (``_check_inside_fraction``), asked whether or not anybody else
    # is on the node.
    return [
        _check(
            CHECK_MEMORY,
            title,
            target,
            STATUS_PASS,
            f"{held}; this run's {asks} fits in the {_gib(left)} left",
            **detail,
        )
    ]


def _mac_weights(target: NodeTarget, ctx: _Context) -> int | None:
    """The bytes of the model's files: as measured, else as the hub lists them."""
    row = ctx.model_rows.get(target.id) or {}
    measured = _int_or_none(row.get("bytes_expected"))
    model = str(ctx.plan.get("model") or "")
    if measured or not model:
        return measured
    try:
        return _int_or_none(
            tools.models.estimate_size(
                model,
                tools.models.get_source(None),
                None,
                list(ctx.plan.get("model_patterns") or []) or None,
            )
        )
    except Exception as exc:  # noqa: BLE001 — unknown, and the line says so
        logger.debug("could not size %s: %s", model, exc)
        return None


def _check_mac_memory(
    target: NodeTarget, ctx: _Context, entry: dict[str, Any] | None
) -> list[Check]:
    """Does the run fit in what this Mac's GPU may use?

    An engine on a Mac takes no fraction, so its claim is what a run of it was
    seen holding (or what the recipe says), and before that the size of the
    model's files. Those are mapped whole, which makes them a floor: the
    context comes on top and nothing sizes it for a GGUF. More than there is
    **fails**, because a floor that does not fit cannot be squeezed in.
    """
    title = "GPU memory"
    entry = entry or {}
    total = _int_or_none(entry.get("total_bytes"))
    detail = {"budget": entry}

    def line(status: str, observed: str, remedy: str = "") -> list[Check]:
        return [_check(CHECK_MEMORY, title, target, status, observed, remedy, **detail)]

    if total is None:
        why = entry.get("reason") or "the agent did not read Metal's limit"
        return line(
            STATUS_WARN,
            f"how much memory the GPU of {target.label} may use is unknown: {why}",
            f"Update the agent on {target.label} if it is an older one. Until "
            "then nothing here can say whether the model fits.",
        )

    model = str(ctx.plan.get("model") or "the model")
    usable = max(0, total - int(entry.get("reserve_bytes") or 0))
    left = int(entry.get("left_bytes") or 0)
    claim = _int_or_none(entry.get("claim_bytes"))
    weights = _mac_weights(target, ctx)
    need = max(claim or 0, weights or 0)
    detail.update(weight_bytes=weights, need_bytes=need or None, usable_bytes=usable)
    if claim and claim >= (weights or 0):
        said = (
            "its recipe says it takes"
            if entry.get("claim_source") == "recipe"
            else "a run of it was seen holding"
        )
        needs = f"{model} needs {_gib(need)} ({said} that)"
    else:
        needs = f"{model} needs at least {_gib(need)}, the size of its files"
    held = _held_text(entry)

    if need > usable:
        return line(
            STATUS_FAIL,
            f"{needs}, and the GPU of {target.label} can use {_gib(usable)}",
            "Run a smaller or more tightly quantised build of the model, or run "
            "it on a node with more memory.",
        )
    if need > left:
        return line(
            STATUS_FAIL,
            f"{needs}, and {_gib(left)} of the {_gib(usable)} the GPU of "
            f"{target.label} can use is left" + (f"; {held}" if held else ""),
            "Stop a run on this Mac or close applications, or run a smaller or "
            "more tightly quantised build of the model.",
        )
    if entry.get("pressure") in ("warning", "critical"):
        return line(
            STATUS_WARN,
            f"macOS reports {entry['pressure']} memory pressure on {target.label}",
            "Close applications or stop a run on this Mac. A start waits while "
            "the pressure is critical, and fails if it stays so.",
        )
    if any(h.get("bytes") is None for h in entry.get("holders") or []):
        return line(
            STATUS_WARN,
            f"{held}; {_gib(left)} is left on what is known",
            "Another run on this Mac could not be measured, so there may be less "
            "room than this. Update the agent if it is an older one.",
        )
    if not need and native_launch.is_system(ctx.plan.get("artifact")):
        return line(
            STATUS_PASS,
            f"macOS keeps its model itself; {_gib(left)} of the {_gib(usable)} the "
            f"GPU of {target.label} can use is left",
        )
    if not need:
        return line(
            STATUS_PASS,
            f"could not work out how big {model} is; {_gib(left)} of the "
            f"{_gib(usable)} the GPU of {target.label} can use is left",
        )
    return line(
        STATUS_PASS,
        f"{needs}, and {_gib(left)} is left"
        + ("" if claim else "; its context comes on top")
        + (f"; {held}" if held else ""),
    )


def _int_or_none(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _model_config(model: str) -> dict[str, Any] | None:
    """The model's ``config.json`` summary, from the catalogue."""
    if not model:
        return None
    try:
        entry = tools.models.get_model(model)
    except Exception:  # pragma: no cover — the catalogue is best effort
        return None
    return (entry or {}).get("config")


def _workload_from_plan(
    plan: dict[str, Any], config: dict[str, Any] | None
) -> vram.Workload:
    """What the deploy asks for, falling back to what the model allows.

    A recipe that does not pin ``max_model_len`` gets whatever the engine
    defaults to, which is the model's own trained maximum — so that is what an
    estimate has to assume. Assuming a small context instead would make the
    check pass for exactly the deploys most likely to fail.
    """
    params = plan.get("params") or {}
    length = _int_or_none(params.get("max_model_len"))
    if length is None and isinstance(config, dict):
        length = _int_or_none(config.get("max_position_embeddings"))
    return vram.Workload(
        max_model_len=length,
        tensor_parallel=_int_or_none(params.get("tensor_parallel")) or 1,
        pipeline_parallel=_int_or_none(params.get("pipeline_parallel")) or 1,
        max_num_seqs=_int_or_none(params.get("max_num_seqs")) or 1,
    )


def _available_bytes(facts: _NodeFacts) -> int | None:
    """Free memory, by the same rule :func:`_check_gpu` reports it.

    On a DGX Spark ``nvidia-smi`` gives no GPU memory at all because the pool
    is unified, so ``/proc/meminfo`` is the answer rather than a zero.
    """
    reported = [g for g in facts.gpus if g.get("memory_free_mib") is not None]
    if reported:
        return sum(int(g["memory_free_mib"] or 0) for g in reported) * 1024 * 1024
    available = facts.meminfo.get("MemAvailable")
    return int(available) if available else None


def _mib(value: int) -> str:
    return f"{value / (1024 * 1024):.0f} MiB"


def _check_memory_shape(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Is the free memory in pieces a GPU can map with large pages?

    Only on unified memory, where the GPU takes its memory from the host's
    pool and the shape of that pool is the shape the weights land in; a card
    with memory of its own is not affected by how the host's RAM is cut up.
    A node that did not report its buddyinfo gets no line: this is advice,
    and a line saying "could not tell" on every node teaches skimming. The
    agent applies both rules and the thresholds this control plane sent; here
    the finding is worded.

    It warns and never blocks: a fragmented node still loads the model, only
    over smaller blocks, and the remedy — dropping caches and compacting with
    the engine stopped — is the operator's call on a node that may be serving.
    """
    facts = ctx.facts[target.id]
    found = facts.findings("memory_shape")
    if not found:
        return []
    finding = found[0]

    title = "Memory shape"
    free = int(finding.get("free_bytes") or 0)
    contiguous = int(finding.get("contiguous_bytes") or 0)
    percent = float(finding.get("contiguous_percent") or 0.0)
    largest = int(finding.get("largest_block_bytes") or 0)
    available = int(facts.meminfo.get("MemAvailable") or 0)
    reclaimable = max(0, available - free)
    observed = (
        f"{_gib(contiguous)} of {_gib(free)} free on {target.label} is in "
        f"blocks of 2 MiB or more ({percent:.0f}%), "
        f"largest {_mib(largest)}"
    )
    if reclaimable:
        observed += f"; {_gib(reclaimable)} more is cache the kernel can drop"
    detail: dict[str, Any] = {
        "page_size_bytes": int(finding.get("page_size_bytes") or 0),
        "free_bytes": free,
        "contiguous_bytes": contiguous,
        "contiguous_percent": percent,
        "largest_block_bytes": largest,
        "reclaimable_bytes": reclaimable,
    }

    if finding.reason == "memory_shape.no_unbroken_block":
        normal_free = int(finding.get("normal_free_bytes") or 0)
        normal_largest = int(finding.get("normal_largest_block_bytes") or 0)
        detail.update(
            no_unbroken_block=True,
            normal_free_bytes=normal_free,
            normal_unbroken_percent=float(
                finding.get("normal_unbroken_percent") or 0.0
            ),
            normal_largest_block_bytes=normal_largest,
        )
        return [
            _check(
                CHECK_MEMORY_SHAPE,
                title,
                target,
                STATUS_WARN,
                f"{_gib(normal_free)} is free in the zone the GPU driver "
                f"allocates from on {target.label}, but almost none of it is in "
                f"blocks of 1 MiB or more (largest {_mib(normal_largest)}). The "
                "engine may not start at all: the driver can fail to build its "
                "context (CUDA_ERROR_OUT_OF_MEMORY in cuDevicePrimaryCtxRetain) "
                "with this much memory free",
                "Tidy the node's memory (Tidy memory, here or on the "
                "node's page). If the blocks do not come "
                "back, reboot the node, or run on another one.",
                **detail,
            )
        ]
    if finding.reason != "memory_shape.fragmented":
        return [
            _check(CHECK_MEMORY_SHAPE, title, target, STATUS_PASS, observed, **detail)
        ]

    return [
        _check(
            CHECK_MEMORY_SHAPE,
            title,
            target,
            STATUS_WARN,
            observed + ", so the weights will land in small blocks",
            "Tidy the node's memory (Tidy memory, here or on the "
            "node's page): it frees the cache and joins "
            "the free blocks, most of what a reboot would.",
            **detail,
        )
    ]


def _check_agent(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Can the node's agent say whether the engine is still alive? (#354)

    A run is watched after readiness by asking the agent for the container's
    process table. An agent older than that operation cannot answer, and the
    control plane never falls back to a shell on the node, so the run would
    sit unverified: say so before it is started. A warning only; the run
    still launches. Silent when the agent is current or says nothing.
    """
    from spark_pulse import tools

    if not tools.agent_update.lacks_liveness_probe(target.id):
        return []
    return [
        _check(
            CHECK_AGENT,
            "Node agent",
            target,
            STATUS_WARN,
            f"the agent on {target.label} is too old to say whether the engine "
            "is still alive after it is ready",
            f"Update the agent on {target.label} (Nodes → Update agent).",
        )
    ]


_CHECKS: tuple[tuple[str, Callable[[NodeTarget, _Context], Any]], ...] = (
    (CHECK_REACHABILITY, _check_reachability),
    (CHECK_DOCKER, _check_runtime),
    (CHECK_GPU, _check_gpu),
    (CHECK_IMAGE, _check_image),
    (CHECK_MODEL, _check_model),
    (CHECK_PORTS, _check_ports),
    (CHECK_INTERFACES, _check_interfaces),
    (CHECK_FABRIC, _check_fabric),
    (CHECK_SPLIT, _check_split),
    (CHECK_DISK, _check_disk),
    (CHECK_MEMORY, _check_memory_budget),
    (CHECK_VRAM, _check_vram),
    (CHECK_MEMORY_SHAPE, _check_memory_shape),
    (CHECK_AGENT, _check_agent),
)


#: What only a node's agent can answer, as an agent too old for ``CheckNode``
#: leaves it: unknown, in report order.
_NODE_CHECK_TITLES = (
    (CHECK_DOCKER, "Container runtime"),
    (CHECK_GPU, "GPU"),
    (CHECK_PORTS, "Ports"),
    (CHECK_DISK, "Disk"),
)

#: The checks that ask the container service and the model catalogue, which an
#: old agent still answers.
_WITHOUT_THE_NODE = (CHECK_IMAGE, CHECK_MODEL)


def checks_for_node(target: NodeTarget, ctx: _Context) -> list[Check]:
    """Every check for one node, in report order.

    An unreachable node short-circuits: every later check would report the same
    "could not ask" and bury the one fact that matters.
    """
    reach = _check_reachability(target, ctx)
    if reach.failed:
        return [reach]
    results: list[Check] = [reach]
    if ctx.facts[target.id].agent_outdated:
        # An agent that predates ``CheckNode`` is a node to update, not a node
        # that is broken: it does not block. What only the agent could say is
        # reported unknown, and the checks that rest on it are left out.
        for check_id, title in _NODE_CHECK_TITLES:
            if check_id == CHECK_DOCKER and _on_mac(ctx.plan):
                continue
            results.append(
                _check(
                    check_id,
                    title,
                    target,
                    STATUS_WARN,
                    f"not checked: the agent on {target.label} is too old to "
                    "answer it",
                    f"Update the agent on {target.label}, then run the "
                    "pre-flight again.",
                    state="unknown",
                )
            )
        for check_id, fn in _CHECKS:
            if check_id in _WITHOUT_THE_NODE:
                produced = fn(target, ctx)
                results.extend([produced] if isinstance(produced, Check) else produced)
        return results
    for _check_id, fn in _CHECKS[1:]:
        produced = fn(target, ctx)
        if isinstance(produced, Check):
            results.append(produced)
        else:
            results.extend(produced)
    if any(c.id == CHECK_MEMORY and c.failed for c in results):
        # A refused budget is the memory answer. The estimate after it
        # compares the model with what is free *now* — a figure the run being
        # refused beside already explains — and a second memory line saying
        # "fits" under one saying "does not" is two answers to one question.
        results = [c for c in results if c.id != CHECK_VRAM]
    return results


# ── The verdict ──────────────────────────────────────────────────────────────


def verdict_for(checks: list[Check]) -> tuple[str, str]:
    """The overall answer, and why — in that order of importance.

    Not the worst status. A pre-flight whose verdict is the maximum of its
    checks reads red whenever anything at all needs doing, and an operator
    stops looking at it. So: a failure blocks, bytes that must move make it
    slow, and everything else is ready with advisories attached.
    """
    failed = [c for c in checks if c.status == STATUS_FAIL]
    if failed:
        nodes = sorted({c.node for c in failed})
        return (
            VERDICT_BLOCKED,
            f"cannot proceed: {len(failed)} check"
            f"{'' if len(failed) == 1 else 's'} failed on "
            f"{', '.join(nodes)}",
        )

    delaying = [c for c in checks if c.delays]
    if delaying:
        total = sum(c.delay_bytes for c in delaying)
        nodes = sorted({c.node for c in delaying})
        moved = f"about {_bytes(total)}" if total else "data of unreported size"
        return (
            VERDICT_SLOW,
            f"will run, but {moved} has to transfer first across "
            f"{', '.join(nodes)}",
        )

    advisories = [c for c in checks if c.status == STATUS_WARN]
    if advisories:
        return (
            VERDICT_READY,
            f"ready; {len(advisories)} advisor"
            f"{'y' if len(advisories) == 1 else 'ies'} worth reading",
        )
    return VERDICT_READY, "ready: every check passed"


# ── Node resolution ──────────────────────────────────────────────────────────


def targets_for(plan: dict[str, Any]) -> list[NodeTarget]:
    """The machines a plan will actually run on.

    A solo plan is a cluster of size one, so it resolves to the control node
    rather than to nothing: that is the machine the container starts on and the
    machine whose ports, disk and image matter.
    """
    addresses = [str(a) for a in (plan.get("nodes") or []) if str(a).strip()]
    records = _registry_records()

    if not addresses:
        control = _control_record(records)
        return [_target_from(control, is_control=True, ranks=(0,))]

    targets: list[NodeTarget] = []
    for rank, address in enumerate(addresses):
        record = records.get(address)
        is_control = bool(record and record.is_control_plane) or _is_local(address)
        targets.append(
            _target_from(record, address=address, is_control=is_control, ranks=(rank,))
        )
    return targets


def _registry_records() -> dict[str, Any]:
    try:
        # registry-all: names a target by address; targets come from the plan.
        return {node.address: node for node in tools.node_registry.list_nodes()}
    except Exception as exc:  # pragma: no cover — an unreadable registry
        logger.debug("could not read the node registry: %s", exc)
        return {}


def _control_record(records: dict[str, Any]) -> Any | None:
    for node in records.values():
        if node.is_control_plane:
            return node
    try:
        return tools.node_registry.self_node()
    except Exception:  # pragma: no cover — best effort
        return None


def _is_local(address: str) -> bool:
    try:
        return bool(tools.node_service.is_local_address(address))
    except Exception:  # pragma: no cover — best effort
        return False


def _target_from(
    record: Any | None,
    address: str = "",
    is_control: bool = False,
    ranks: tuple[int, ...] = (),
) -> NodeTarget:
    if record is None:
        resolved = address or "localhost"
        return NodeTarget(
            id=f"address:{resolved}",
            label=("this machine" if is_control else resolved),
            address=resolved,
            is_control_plane=is_control,
            ranks=ranks,
        )
    return NodeTarget(
        id=record.id,
        label=record.label,
        address=address or record.address,
        is_control_plane=is_control or record.is_control_plane,
        ssh_user=record.ssh_user,
        ethernet_interface=record.ethernet_interface,
        infiniband_interfaces=tuple(record.infiniband_interfaces),
        ranks=ranks,
    )


# ── Gathering the container and model facts ──────────────────────────────────


def _engine_rows(
    targets: list[NodeTarget], plan: dict[str, Any], resolve: Callable[[Any], Any]
) -> tuple[dict[str, dict[str, Any]], str, int]:
    """Whether the Mac holds the planned engine, in the shape of an image row."""
    rows: dict[str, dict[str, Any]] = {}
    for target in targets:
        node = tools.node_service.Node(
            id=target.id,
            address="" if target.is_control_plane else target.address,
            is_self=target.is_control_plane,
            ssh_user=target.ssh_user,
        )
        try:
            engine = native_launch.installed_for(resolve(node), plan)
            held = bool(engine.present)
            rows[target.id] = {
                "present": held,
                "matches": held,
                "error": None,
                "reason": str(engine.reason or ""),
            }
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            error = str(exc)[:300] or type(exc).__name__
            rows[target.id] = {"present": False, "matches": False, "error": error}
    return rows, "", int(plan["artifact"].get("size") or 0)


def _image_rows(
    targets: list[NodeTarget],
    plan: dict[str, Any],
    services: Callable[[Any], Any] | None,
) -> tuple[dict[str, dict[str, Any]], str, int]:
    """What each node holds for the planned image, compared by digest."""
    ref = str(plan.get("image_ref") or "")
    rows: dict[str, dict[str, Any]] = {}
    if not ref:
        return rows, "", 0

    resolve = services or tools.node_service.NodeServices()
    if _on_mac(plan):
        return _engine_rows(targets, plan, resolve)
    wanted_digest = str(tools.registry.location_for(ref).digest or "")
    size = int(plan.get("image_size_bytes") or 0)
    control_id = ""

    def _one(target: NodeTarget) -> dict[str, Any]:
        node = tools.node_service.Node(
            id=target.id,
            address="" if target.is_control_plane else target.address,
            is_self=target.is_control_plane,
            ssh_user=target.ssh_user,
        )
        try:
            info = resolve(node).image_info(ref)
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            return {"present": False, "error": str(exc)[:300] or type(exc).__name__}
        if info is None:
            return {"present": False, "error": None}
        digests = [
            str(entry).partition("@")[2] for entry in (info.get("repo_digests") or [])
        ]
        return {
            "present": True,
            "error": None,
            "image_id": str(info.get("id") or ""),
            "digest": digests[0] if digests else "",
            "digests": digests,
            "size_bytes": int(info.get("size_bytes") or 0),
        }

    with ThreadPoolExecutor(max_workers=max(1, len(targets))) as pool:
        gathered = list(pool.map(_one, targets))

    control_holds_it = False
    for target, row in zip(targets, gathered):
        rows[target.id] = row
        if target.is_control_plane:
            control_id = str(row.get("image_id") or "")
            if not wanted_digest and row.get("digest"):
                wanted_digest = str(row["digest"])
            control_holds_it = bool(
                row.get("present")
                and (not wanted_digest or wanted_digest in (row.get("digests") or []))
            )
            size = size or int(row.get("size_bytes") or 0)

    # A node "matches" when it carries the pinned digest. A matching *tag* is
    # never enough — same tag, different digest is the drift case itself, and
    # refreshing it is the point. The one fallback is a peer whose daemon
    # reports no repo digest at all: then an image ID identical to the control
    # node's is the same content, and only if the control node holds the
    # pinned digest in the first place.
    for target in targets:
        row = rows[target.id]
        if not row.get("present"):
            row["matches"] = False
            continue
        digests = row.get("digests") or []
        if wanted_digest:
            row["matches"] = wanted_digest in digests
        else:
            row["matches"] = target.is_control_plane or not control_id
        if row["matches"] or target.is_control_plane or not control_holds_it:
            continue
        row["matches"] = bool(
            not digests and control_id and row.get("image_id") == control_id
        )

    return rows, wanted_digest, size


def _registry_sizes(
    targets: list[NodeTarget], ref: str, rows: dict[str, dict[str, Any]]
) -> dict[str, int]:
    """What a pull moves to each node that needs one, asked of the registry.

    Per node because it is per platform: an amd64 desktop and an arm64 Spark
    pull different manifests. Only for a node whose copy does not match — a
    node that holds the image moves nothing, and asking would cost a request
    for an answer nobody reads. A node whose platform is unknown, or a
    registry that does not answer, is left out: unknown, not a guess.
    """
    needing = [t for t in targets if not (rows.get(t.id) or {}).get("matches")]
    if not ref or not needing or _no_registry():
        return {}
    platforms = {n.id: n.platform for n in tools.recipe_fit.fleet() or [] if n.platform}
    sizes: dict[str, int] = {}
    asked: dict[str, int | None] = {}
    for target in needing:
        platform = platforms.get(target.id, "")
        if not platform:
            continue
        if platform not in asked:
            asked[platform] = tools.image_size.transfer_bytes(ref, platform)
        if asked[platform]:
            sizes[target.id] = int(asked[platform] or 0)
    return sizes


def _model_rows(
    targets: list[NodeTarget],
    plan: dict[str, Any],
    presence: Callable[..., dict[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Per-node model state, from the hub-cache verifier phase B shipped."""
    model = str(plan.get("model") or "")
    rows: dict[str, dict[str, Any]] = {}
    if not model:
        return rows, 0

    peers = [t for t in targets if not t.is_control_plane]
    ask = presence or tools.models.presence
    try:
        report = ask(model, [t.address for t in peers])
    except Exception as exc:  # noqa: BLE001 — report it rather than raise
        logger.debug("model presence failed for %s: %s", model, exc)
        error = str(exc)[:300] or type(exc).__name__
        return {t.id: {"error": error} for t in targets}, 0

    local = report.get("local_report") or {}
    local_state = str(report.get("local_state") or local.get("state") or "absent")
    by_address = {str(row.get("node")): row for row in report.get("nodes") or []}
    expected = int(local.get("bytes_expected") or 0)

    for target in targets:
        if target.is_control_plane:
            rows[target.id] = {
                "state": local_state,
                "reason": local.get("reason", ""),
                "bytes_expected": expected,
                "bytes_present": int(local.get("bytes_present") or 0),
                "files_present": int(local.get("files_present") or 0),
                "missing": list(local.get("missing") or []),
                "missing_count": int(local.get("missing_count") or 0),
                "error": None,
            }
            continue
        row = dict(by_address.get(target.address) or {})
        row.setdefault("state", "absent")
        # A node that reports no expectation of its own inherits the control
        # node's: the manifest is the same document on every machine.
        if not row.get("bytes_expected"):
            row["bytes_expected"] = expected
        # The deploy copies from the control node's verified copy to every
        # node whose rank loads the model: all of them, except the workers of
        # an engine that serves over RPC, which load nothing.
        loads = not plan.get("rpc_port") or 0 in target.ranks
        # A node that could not be asked is not copied to: the deploy only
        # warns (``replication._needed``), so the check must not promise it.
        row["copied_by_deploy"] = (
            local_state == "verified" and loads and not row.get("error")
        )
        rows[target.id] = row

    largest = max(
        (int(row.get("bytes_expected") or 0) for row in rows.values()),
        default=0,
    )
    return rows, largest


# ── The entry point ──────────────────────────────────────────────────────────


def run(
    recipe_id: str = "",
    *,
    engine: str | None = None,
    variant: str | None = None,
    model: str | None = None,
    params: dict[str, Any] | None = None,
    extra_args: list[str] | None = None,
    nodes: list[str] | None = None,
    allow_missing_model: bool = True,
    skip_memory_fit: bool = False,
    plan: dict[str, Any] | None = None,
    deadline: float | None = None,
    targets: list[NodeTarget] | None = None,
    checker_factory: Callable[..., node_checks.Checker] | None = None,
    services: Callable[[Any], Any] | None = None,
    model_presence: Callable[..., dict[str, Any]] | None = None,
    model_config: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Run every pre-flight check for a deployment and report the verdict.

    Takes the same inputs as the deploy plan, and resolves the plan itself when
    one is not handed in, so an operator asks the same question of the
    pre-flight that they asked of the preview.

    Args:
        recipe_id: The recipe to plan. Ignored when ``plan`` is supplied.
        engine, variant, model, params, extra_args, nodes, allow_missing_model:
            The plan's own knobs, passed through unchanged.
        plan: An already-resolved plan, to avoid planning twice.
        deadline: ``time.monotonic()`` by which the node reads must be done; a
            node asked past it reads as unreachable. None: no deadline of its own.
        targets: Override the node set (tests).
        checker_factory: Builds the node checker for a node (simulation,
            tests).
        services: Node-service resolver, shared by the node checkers and the
            container-fact checks (simulation, tests).
        model_presence: The model verifier seam (simulation, tests).
        model_config: The model-config reader seam (tests).

    Returns:
        The report: verdict, summary, every check, and the checks split into
        what blocks, what delays and what is merely worth reading.
    """
    if plan is None:
        plan = tools.deploy_dispatch.plan_deployment(
            recipe_id=recipe_id,
            engine=engine,
            variant=variant,
            model=model,
            params=params or {},
            extra_args=extra_args or [],
            nodes=nodes or None,
            allow_missing_model=allow_missing_model,
            skip_memory_fit=skip_memory_fit,
        )

    node_targets = targets if targets is not None else targets_for(plan)
    hub_dir = _hub_dir()
    node_count = max(1, int(plan.get("node_count") or 1))
    build_checker = checker_factory or (
        lambda target: checker_for(target, services=services)
    )
    checkers = {t.id: build_checker(t) for t in node_targets}
    if deadline is not None:
        for each in checkers.values():
            if hasattr(each, "deadline"):
                each.deadline = deadline

    with ThreadPoolExecutor(max_workers=max(1, len(node_targets))) as pool:
        gathered = list(
            pool.map(
                lambda target: _gather(target, checkers[target.id], plan, node_count),
                node_targets,
            )
        )
    facts = {t.id: f for t, f in zip(node_targets, gathered)}

    # An agent that only predates ``CheckNode`` still answers the container
    # service and the model catalogue, so it is asked for them.
    answering = [
        t for t in node_targets if facts[t.id].reachable or facts[t.id].agent_outdated
    ]
    reachable = [t for t in node_targets if facts[t.id].reachable]
    image_rows, wanted_digest, image_bytes = _image_rows(answering, plan, services)
    image_bytes_by_node = _registry_sizes(
        answering,
        "" if _on_mac(plan) else str(plan.get("image_ref") or ""),
        image_rows,
    )
    model_rows, model_bytes = _model_rows(answering, plan, model_presence)
    read_config = model_config or _model_config

    ctx = _Context(
        plan=plan,
        targets=node_targets,
        facts=facts,
        image_rows=image_rows,
        model_rows=model_rows,
        hub_dir=hub_dir,
        image_bytes=image_bytes,
        image_bytes_by_node=image_bytes_by_node,
        model_bytes=model_bytes,
        wanted_digest=wanted_digest,
        model_config=read_config(str(plan.get("model") or "")),
    )

    # The disk is asked last: how many bytes land where is only known once
    # the images and the weights have been looked for on each node.
    with ThreadPoolExecutor(max_workers=max(1, len(reachable))) as pool:
        list(
            pool.map(
                lambda target: _measure_disk(
                    target,
                    checkers[target.id],
                    facts[target.id],
                    _needed_image_bytes(target, ctx),
                    _needed_model_bytes(target, ctx),
                    hub_dir,
                ),
                reachable,
            )
        )

    checks: list[Check] = []
    for target in node_targets:
        checks.extend(checks_for_node(target, ctx))
    if plan.get("mod_errors") and node_targets:
        # Not a node's finding but the run's: stated once, on the head.
        checks.append(
            _check(
                CHECK_MODS,
                "Mods",
                node_targets[0],
                STATUS_FAIL,
                "; ".join(str(e) for e in plan["mod_errors"]),
                "Fix or remove the mod in custom-mods, or change mod.network_policy, "
                "then run the pre-flight again.",
            )
        )

    verdict, summary = verdict_for(checks)
    blocking = [c for c in checks if c.status == STATUS_FAIL]
    delaying = [c for c in checks if c.delays]
    advisories = [c for c in checks if c.status == STATUS_WARN and not c.delays]

    return {
        "verdict": verdict,
        "summary": summary,
        "can_proceed": verdict != VERDICT_BLOCKED,
        "delays": bool(delaying),
        "estimated_transfer_bytes": sum(c.delay_bytes for c in delaying),
        "counts": {
            STATUS_PASS: sum(1 for c in checks if c.status == STATUS_PASS),
            STATUS_WARN: sum(1 for c in checks if c.status == STATUS_WARN),
            STATUS_FAIL: len(blocking),
        },
        "nodes": [t.to_dict() for t in node_targets],
        "checks": [c.to_dict() for c in checks],
        "blocking": [c.to_dict() for c in blocking],
        "delaying": [c.to_dict() for c in delaying],
        "advisories": [c.to_dict() for c in advisories],
        "plan": {
            "recipe_id": plan.get("recipe_id", ""),
            "engine": plan.get("engine", ""),
            "variant": plan.get("variant", ""),
            "image_ref": plan.get("image_ref", ""),
            "model": plan.get("model", ""),
            "port": plan.get("port"),
            "rendezvous_port": plan.get("rendezvous_port"),
            "node_count": plan.get("node_count", 1),
        },
        "checked_at": _now(),
    }


def _hub_dir() -> str:
    try:
        return str(tools.models.hub_dir())
    except Exception:  # pragma: no cover — best effort
        return "~/.cache/huggingface/hub"


__all__ = [
    "CHECK_DISK",
    "CHECK_DOCKER",
    "CHECK_FABRIC",
    "CHECK_GPU",
    "CHECK_IMAGE",
    "CHECK_INTERFACES",
    "CHECK_AGENT",
    "CHECK_MEMORY_SHAPE",
    "CHECK_MODEL",
    "CHECK_MODS",
    "CHECK_ORDER",
    "CHECK_PORTS",
    "CHECK_REACHABILITY",
    "CHECK_TOOLKIT",
    "CHECK_SPLIT",
    "CHECK_VRAM",
    "DISK_HEADROOM",
    "STATUSES",
    "STATUS_FAIL",
    "STATUS_PASS",
    "STATUS_WARN",
    "VERDICTS",
    "VERDICT_BLOCKED",
    "VERDICT_READY",
    "VERDICT_SLOW",
    "AgentNodeChecker",
    "Check",
    "NodeTarget",
    "checker_for",
    "checks_for_node",
    "run",
    "targets_for",
    "verdict_for",
]
