"""Connected agents for the simulated fleet.

A simulated install should look like a healthy one: every node enrolled, its
agent connected with the version this build ships, its ports reported, its
helper as its profile says. This module does that with the real transport and
nothing special-cased above it. Each node of the registry enrols through the
control plane's own enrolment listener (a real token, a real certificate from a
throwaway CA), opens a real mTLS session to the hub, and then answers the typed
commands it is sent from the simulated node's own model: the same
`MockDockerService` the deploy path already asks, so a node's agent and its
containers agree.

What it answers is what the pages that ask a node over the hub really ask:
facts and heartbeats, `Diagnose` and `CheckNode` (the doctor and the health
sweep), the helper (`GetHelperStatus`, `InvokeHelper`), `ProbeOutbound`,
`GetNodeStats` and `GetHostEvents`. Anything else is answered as an agent that
does not know the operation does (`UnknownOp`), which every caller already reads
as "unavailable", never as an error of the node.

Nothing here runs outside simulation (:func:`start` refuses), and nothing it
creates outlives the process: the CA and every identity live in a temporary
directory, and the ledger rows it writes are removed on the way out.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from typing import Any

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.errors import UNKNOWN_OP, NodeUnreachable
from spark_pulse.mock import agent_node
from spark_pulse.version import __version__

logger = logging.getLogger(__name__)

__all__ = ["ENV", "SimulatedAgents", "enabled", "node_facts", "start"]

#: ``0`` turns the simulated agents off. They are on in simulation unless this
#: says otherwise; the test suite turns them off so an existing test sees what
#: it always saw, and a test of them turns them on.
ENV = "SPARK_PULSE_SIM_AGENTS"

#: Seconds between heartbeats. Liveness is healthy within 15 s of the last.
BEAT_SECONDS = 5.0

#: What a current agent answers about itself that the control plane reads
#: before it asks (``agent/src/facts.rs`` ``CAPABILITIES``): the liveness probe
#: and the two typed reads, and tilde paths, which every profile already had.
CAPABILITIES = ("probe_serve_process", "check_node", "diagnose", "tilde_paths")


def enabled() -> bool:
    """Whether a simulated start gives its nodes connected agents."""
    from spark_pulse.tools import is_simulation

    return is_simulation() and os.environ.get(ENV, "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def node_facts(record: Any) -> pb.NodeFacts:
    """What the agent of the simulated node ``record`` says about itself.

    The node's profile (hardware, runtime, helper units, a Mac's readings) with
    what makes it this node and not the next: its own name, machine-id, boot-id
    and fingerprints, and the ports its registry row says it is cabled on.
    """
    from spark_pulse.mock import profiles

    profile = profiles.profile_for(record.address)
    facts = profile.facts()
    facts.hostname = record.name or record.address
    facts.agent_version = __version__
    # No digest: this build ships no binary a simulated node could be running,
    # so "current" is decided from the version, which is the same as ours.
    facts.binary_sha256 = ""
    facts.machine_id = record.machine_id or _digest("machine", record.id)[:32]
    facts.boot_id = "sim-boot-" + record.id[:8]
    facts.hardware_fingerprint = _digest("hardware", record.id)
    facts.stable_fingerprint = _digest("stable", record.id)
    facts.fingerprint_v2 = _digest("v2", record.id)
    capabilities = list(facts.capabilities)
    if profile.mac is None:
        for name in CAPABILITIES:
            if name not in capabilities:
                capabilities.append(name)
    del facts.capabilities[:]
    facts.capabilities.extend(capabilities)
    if profile.mac is None:
        _add_ports(facts, record, profile)
    return facts


def _add_ports(facts: pb.NodeFacts, record: Any, profile: Any) -> None:
    """The ConnectX ports, and the addresses the registry says each holds."""
    addresses = list(record.fabric_addresses or ())
    for index, (hca, netdev) in enumerate(profile.rdma_ports):
        facts.roce_links.add(hca=hca, netdev=netdev, is_up=True)
        facts.infiniband_interfaces.append(hca)
        facts.interfaces.add(
            name=netdev,
            ip=addresses[index] if index < len(addresses) else "",
            prefix_length=24 if index < len(addresses) else 0,
            mtu=9000,
            is_up=True,
            type="ethernet",
        )
    facts.interfaces.add(
        name="enP7s7", ip=record.address, prefix_length=24, mtu=1500, is_up=True
    )


def _failure(command: pb.Command, kind: str, message: str) -> pb.CommandResult:
    result = pb.CommandResult(command_id=command.command_id)
    result.failure.CopyFrom(pb.CommandFailure(type=kind, message=message))
    return result


#: op -> (outcome field, how to ask the simulated node's service).
_ASKS = {
    "diagnose": ("diagnosis", lambda svc, op: svc.diagnose(op)),
    "check_node": ("node_checks", lambda svc, op: svc.check_node(op)),
    "get_helper_status": ("helper_status", lambda svc, op: svc.get_helper_status()),
    "invoke_helper": (
        "helper_answer",
        lambda svc, op: svc.invoke_helper(op.unit, bytes(op.request)),
    ),
    "probe_outbound": (
        "outbound",
        lambda svc, op: svc.probe_outbound(
            list(op.registries), op.periodic, list(op.hf_endpoints), op.stop
        ),
    ),
    "get_node_stats": (
        "stats",
        lambda svc, op: svc.get_node_stats(list(op.include), op.stall_event_ms),
    ),
    "get_host_events": (
        "host_events",
        lambda svc, op: svc.get_host_events(op.after_seq, op.max_events, op.boot_epoch),
    ),
}


class SimulatedAgents:
    """The connected agents of one simulated control plane."""

    def __init__(self, runtime: Any, directory: Any) -> None:
        self.runtime = runtime
        self.directory = directory
        self.stubs: dict[str, agent_node.AgentStub] = {}
        self._facts: dict[str, pb.NodeFacts] = {}
        self._beats: list[asyncio.Task] = []
        #: The helper units this set marked absent, as ``(service, unit)``. A
        #: control node's service is one process-wide object, so what is set
        #: on it outlives these agents unless :meth:`stop` takes it back.
        self._marked_absent: list[tuple[Any, str]] = []

    # ── What a node answers ──────────────────────────────────────────────

    def _handler(self, node_id: str):
        def handle(command: pb.Command) -> pb.CommandResult | None:
            op = command.WhichOneof("op")
            result = pb.CommandResult(command_id=command.command_id)
            if op == "get_facts":
                result.facts.CopyFrom(self._facts[node_id])
                return result
            ask = _ASKS.get(op or "")
            if ask is None:
                return _failure(
                    command, UNKNOWN_OP, f"{op} is not simulated on this node"
                )
            outcome, call = ask
            try:
                answer = call(self._service(node_id), getattr(command, op))
            except NodeUnreachable:
                return None  # a node made unreachable stays silent: unknown
            except Exception as exc:  # noqa: BLE001 — a definite failure
                return _failure(
                    command,
                    getattr(exc, "error_type", "") or type(exc).__name__,
                    getattr(exc, "error_message", "") or str(exc),
                )
            getattr(result, outcome).CopyFrom(answer)
            return result

        return handle

    def _service(self, node_id: str) -> Any:
        from spark_pulse.mock import node_registry, profiles
        from spark_pulse.mock import node_service as simulated

        record = node_registry.get_node(node_id)
        if record is None:
            raise KeyError(node_id)
        # The node the deploy path builds for this address, so a node's agent
        # and its containers are the same simulated machine.
        service = simulated.service_for(simulated.node_for(record.address))
        if not profiles.profile_for(record.address).helper_units:
            # A profile that names no helper has none installed. These agents
            # are current: not one "too old to ask", which is what an empty
            # table reads as for the tests that want exactly that.
            for unit in ("SERVE", "ACTIONS", "CACHES"):
                held: Any = getattr(service, "docker", service)
                if unit not in held.helper_overrides:
                    held.helper_overrides[unit] = "ABSENT"
                    self._marked_absent.append((held, unit))
        return service

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def start(self, records: list[Any]) -> None:
        server = self.runtime.server
        for record in records:
            # An earlier run's row would read a new key as a reimage.
            await asyncio.to_thread(server.ledger.remove, record.id)
            facts = node_facts(record)
            self._facts[record.id] = facts
            await server.window_enter()
            try:
                identity = await agent_node.enroll(
                    server,
                    record.name or record.address,
                    self.directory / record.id,
                    token=server.mint_token(record.name, node_id=record.id),
                    node_facts=facts,
                )
            finally:
                await server.window_exit()
            stub = agent_node.AgentStub(
                identity,
                server.session_target(),
                handler=self._handler(record.id),
                node_facts=facts,
            )
            await stub.connect()
            # Settles what its helper reads as before any page asks.
            self._service(record.id)
            self.stubs[record.id] = stub
            self._beats.append(
                asyncio.create_task(self._beat(stub), name=f"sim-beat-{record.id}")
            )
            if record.is_control_plane:
                self.runtime.local = _SimulatedLocalAgent(record.id)
        logger.info("simulated agents connected: %d", len(self.stubs))

    async def _beat(self, stub: agent_node.AgentStub) -> None:
        seq = 1
        while True:
            await asyncio.sleep(BEAT_SECONDS)
            seq += 1
            stub.beat(seq)

    async def stop(self) -> None:
        for task in self._beats:
            task.cancel()
        await asyncio.gather(*self._beats, return_exceptions=True)
        self._beats.clear()
        for stub in self.stubs.values():
            await stub.close()
        ledger = self.runtime.server.ledger
        for node_id in self.stubs:
            await asyncio.to_thread(ledger.remove, node_id)
        self.stubs.clear()
        for held, unit in self._marked_absent:
            if held.helper_overrides.get(unit) == "ABSENT":
                del held.helper_overrides[unit]
        self._marked_absent.clear()
        if isinstance(self.runtime.local, _SimulatedLocalAgent):
            self.runtime.local = None


class _SimulatedLocalAgent:
    """Stands where the control node's own agent process stands."""

    def __init__(self, node_id: str) -> None:
        self.node_id = node_id

    async def stop(self) -> None:
        return None


async def start(runtime: Any, directory: Any) -> SimulatedAgents:
    """Enrol and connect an agent for each node of the simulated registry."""
    from spark_pulse.tools import is_simulation

    if not is_simulation():
        raise RuntimeError("simulated agents run only in simulation")
    from spark_pulse.mock import node_registry

    agents = SimulatedAgents(runtime, directory)
    records = node_registry.admitted_nodes()
    try:
        await agents.start(records)
    except BaseException:
        await agents.stop()
        raise
    return agents
