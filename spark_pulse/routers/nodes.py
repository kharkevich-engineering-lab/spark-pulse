"""Node registry API — the persisted set of machines, and how peers are found.

Thin over :mod:`spark_pulse.tools.node_registry`, which owns every rule. Three
things about the shape are deliberate:

* ``POST`` never takes an id. Identity is minted server-side, so a client
  cannot name a node into existence twice or collide two machines onto one
  record. See the registry module's docstring for why that matters here.
* ``/discover`` and ``/diagnostics`` are declared before ``/{node_id}``.
  FastAPI matches in declaration order, so the literal routes have to come
  first or ``discover`` would arrive as a node id.
* ``/discover`` cannot fail. mDNS being unavailable is reported in the payload
  as ``mdns_available: false`` with an empty peer list, because "no peers
  found" is the honest answer and adding a node by address always works.
* ``/{node_id}/host-key`` then ``/{node_id}/install`` is how an agent gets onto
  a registered machine from the browser. Two calls, because the operator must
  see the host key's fingerprint before any secret is sent, and the install
  carries the fingerprint that was shown so a key that changed in between is
  refused. The credentials in the install body — a password, a private key
  and its passphrase, a sudo password — are used for that one call and stored
  nowhere: what the registry keeps afterwards is the SSH user, and what the
  node keeps is the control plane's public key.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query

from spark_pulse import tools
from spark_pulse.agent import doctor as node_doctor
from spark_pulse.agent import node_tuning
from spark_pulse.agent import onboarding
from spark_pulse.agent.doctor_checks import helper_currency
from spark_pulse.agent.doctor_checks.helper import CONTROL_REMEDY
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.bootstrap import ExistingIdentity
from spark_pulse.config import config
from spark_pulse.agent.bootstrap_transport import (
    AuthFailed,
    BootstrapError,
    HostKeyDeclined,
    Unreachable,
    UnusableKey,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/nodes", tags=["nodes"])


def _node_payload(node: Any) -> dict[str, Any]:
    """The record, with what the agent transport knows laid over it.

    The registry's ``state`` is what was last *written*; the hub knows what is
    true now. When the transport is up and the node is enrolled, ``state`` is
    the hub's liveness, and ``agent`` says whether the machine has an agent at
    all — which is the difference between "add one" and "it is down".
    """
    data = node.to_dict()
    if tools.node_registry.is_inert_control(node):
        # Control-only with a control row left by an earlier run: it is neither
        # schedulable nor connected, so no page needs a case for it.
        data["schedulable"] = False
        data["state"] = "unknown"
        data["outbound"] = tools.outbound.reach_payload(None)
        data["agent"] = {"enrolled": False, "connected": False}
        return data
    # Whether the node reaches the Hub and the registries, as its agent last
    # reported; ``unknown`` throughout for an older agent or one never asked.
    data["outbound"] = tools.outbound.reach_payload(
        tools.node_facts.facts_for(node.id),
        received_age=tools.node_facts.facts_age(node.id),
    )
    runtime = agent_runtime.current()
    if runtime is None:
        data["agent"] = {"enrolled": False, "connected": False}
        return data
    node_id = runtime.control_node_id if node.is_control_plane else node.id
    enrolled = bool(node_id) and runtime.server.ledger.get(node_id) is not None
    connection = runtime.hub.get(node_id) if enrolled else None
    data["agent"] = {
        "enrolled": enrolled,
        "connected": connection is not None,
        **_agent_currency(connection),
        "runtime": _container_runtime(connection),
    }
    # `current` | `pending` | `unavailable: <reason>` (#302), read from the live units
    # of a connected node, else the last look (absent until there was one).
    data["helper_update"] = (
        tools.agent_update.helper_state_now(node)
        if connection is not None
        else tools.agent_update.helper_update_state(node_id)
    )
    if enrolled:
        data["state"] = runtime.hub.liveness(node_id).value
    return data


def _agent_currency(connection: Any | None) -> dict[str, Any]:
    """What the node runs against what this control plane ships.

    ``current`` is decided from the binary's digest when the agent reports
    one — bytes cannot lie about which build they are — and from the
    version string only for an agent too old to report a digest. ``None``
    when there is no connection to ask.
    """
    from spark_pulse.agent.bundle import is_current
    from spark_pulse.version import __version__

    if connection is None:
        return {"version": "", "current": None, "control_plane_version": __version__}
    version = str(connection.agent_version or connection.facts.agent_version or "")
    digest = str(getattr(connection.facts, "binary_sha256", "") or "")
    if digest:
        platform = str(getattr(connection.facts, "platform", "") or "")
        current = is_current(digest, platform)
    else:
        current = bool(version) and version == __version__
    return {
        "version": version,
        "current": current,
        "control_plane_version": __version__,
    }


def _container_runtime(connection: Any | None) -> dict[str, Any] | None:
    """The container runtime the node's agent reports (#166).

    ``None`` without a connection to ask. ``name`` is empty when the agent
    is too old to say, or when no daemon answered it — unknown, which is not
    the same as Docker.
    """
    if connection is None:
        return None
    facts = connection.facts
    return {
        "name": str(getattr(facts, "container_runtime", "") or ""),
        "version": str(getattr(facts, "runtime_version", "") or ""),
        "rootless": bool(getattr(facts, "rootless", False)),
        "cdi_devices": list(getattr(facts, "cdi_devices", ()) or ()),
    }


def _peer_payload(peer: Any) -> dict[str, Any]:
    return {
        "address": peer.address,
        "port": peer.port,
        "service": peer.service,
        "hostname": peer.hostname,
        "instance": peer.instance,
        "node_id": peer.node_id,
        "version": peer.version,
        "is_spark_pulse": peer.is_spark_pulse,
        # Every address and service this machine answered on. One host
        # advertises once per address family per interface, so these are what
        # let the UI show it once rather than six times.
        "addresses": list(getattr(peer, "addresses", ()) or [peer.address]),
        "services": list(getattr(peer, "services", ()) or [peer.service]),
    }


# ── Literal routes, before the parameterised one ─────────────────────────────


@router.get("/discover")
def discover(timeout: float = Query(3.0, ge=0.1, le=15.0)):
    """Browse the LAN for peers over mDNS.

    Returns both ``_spark-pulse._tcp`` responders, which identify themselves,
    and ``_ssh._tcp`` ones, which are what a Spark advertises before it has
    ever run Spark Pulse. ``registered`` marks the peers already in the
    registry so the UI does not offer to add them twice.
    """
    # inert-control: only marks addresses already registered; own addresses
    # are filtered separately below when the control agent is off.
    nodes = tools.node_registry.list_nodes()
    known = {node.address for node in nodes}
    peers = tools.discovery.browse_peers(timeout=timeout)
    if not config.control_agent_enabled:
        # Control-only: this machine's own announcement is not a node to add,
        # whatever a stale control row from an earlier run says.
        peers = [
            peer
            for peer in peers
            if not any(
                tools.node_service.is_local_address(a)
                for a in (getattr(peer, "addresses", ()) or [peer.address])
            )
        ]
    return {
        "mdns_available": tools.discovery.mdns_available(),
        "peers": [
            {
                **_peer_payload(peer),
                # Match on every address it answered on: a node registered by
                # its IPv6 address is still the same machine.
                "registered": bool(
                    known & set(getattr(peer, "addresses", ()) or [peer.address])
                ),
            }
            for peer in peers
        ],
    }


@router.get("/diagnostics")
def diagnostics():
    """Findings about the cluster's identity and networking, with remedies.

    Never an error list: everything here is a condition the cluster runs with
    and that costs an afternoon when it is not named.
    """
    findings = tools.node_registry.diagnose()
    return {"findings": [finding.to_dict() for finding in findings]}


# ── The registry ─────────────────────────────────────────────────────────────


@router.get("")
def list_nodes():
    """Every registered node, control plane first."""
    # inert-control: _node_payload reports it as not connected, not schedulable.
    return [_node_payload(node) for node in tools.node_registry.list_nodes()]


@router.post("")
def add_node(body: dict[str, Any] = Body(...)):
    """Register a node. The id is minted here and is not a client's to choose."""
    if "id" in body:
        raise HTTPException(
            status_code=400,
            detail="a node id is minted by the server and cannot be supplied",
        )
    try:
        node = tools.node_registry.add_node(
            name=str(body.get("name") or ""),
            address=str(body.get("address") or ""),
            ssh_user=str(body.get("ssh_user") or ""),
            ssh_key_path=str(body.get("ssh_key_path") or ""),
            ethernet_interface=str(body.get("ethernet_interface") or ""),
            infiniband_interfaces=[
                str(name) for name in (body.get("infiniband_interfaces") or [])
            ],
            fabric_mode=str(body.get("fabric_mode") or ""),
            state=str(body.get("state") or "unknown"),
            machine_id=str(body.get("machine_id") or ""),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _node_payload(node)


@router.get("/{node_id}")
def get_node(node_id: str):
    """One node by its minted id."""
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return _node_payload(node)


@router.patch("/{node_id}")
def update_node(node_id: str, body: dict[str, Any] = Body(...)):
    """Change a node's editable fields.

    ``id`` and ``is_control_plane`` are not among them: identity does not move,
    and which machine we are running on is not an editable opinion.
    ``schedulable: false`` gates new placements only; a run already on the node
    is left alone. It is refused (409) when it would leave no schedulable node.
    """
    if body.get("schedulable") is False:
        others = [
            n
            for n in tools.node_registry.schedulable_of(
                tools.node_registry.list_nodes()
            )
            if n.id != node_id
        ]
        if not others and tools.node_registry.get_node(node_id) is not None:
            raise HTTPException(
                status_code=409,
                detail="this is the only schedulable node; marking it not "
                "schedulable would leave nowhere to place a run",
            )
    try:
        node = tools.node_registry.update_node(node_id, **body)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _node_payload(node)


@router.get("/{node_id}/host-key")
async def node_host_key(node_id: str, port: int = Query(22, ge=1, le=65535)):
    """The SSH host key the node offers, for the operator to confirm.

    Nothing is sent to the node here — no username, no secret — so this is
    safe to call on an address that turns out to be the wrong machine.
    """
    node = _peer_or_404(node_id)
    try:
        key = await onboarding.host_key_of(node.address, port)
    except Unreachable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except BootstrapError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "host": key.host,
        "port": key.port,
        "algorithm": key.algorithm,
        "fingerprint": key.fingerprint,
    }


@router.get("/{node_id}/signals")
def get_node_signals(
    node_id: str,
    window: int = Query(
        3600,
        ge=10,
        le=3600,
        description="Seconds of history to return, at most an hour",
    ),
    since: float | None = Query(
        None, description="Unix seconds: return only readings newer than this"
    ),
) -> dict[str, Any]:
    """Memory pressure on one node: PSI and the reclaim counters.

    ``{available, reason, detail, series}`` — the shape of the engine metrics
    route. The series is in this process's memory and is empty after a
    restart; ``started_at`` says when it began. ``since`` returns only the
    readings newer than it, so a page loads the window once and then polls
    for the difference.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.host_signals.snapshot(node_id, float(window), since)


@router.get("/{node_id}/events")
def get_node_events(
    node_id: str,
    limit: int = Query(200, ge=1, le=1000, description="Events to return"),
    before_id: int | None = Query(
        None,
        ge=1,
        description="Page cursor: only events with a smaller id come back "
        "(`next_before_id` of the previous page)",
    ),
    kind: str | None = Query(
        None, description="Only this kind, e.g. gpu.xid or mem.oom_kill"
    ),
) -> dict[str, Any]:
    """What the node's host reported, newest first: Xid, OOM kills, stalls.

    ``{node_id, events, total, limit, next_before_id, reachable, reason,
    detail}``; send ``next_before_id`` back as ``before_id`` for the next page. Each event
    is ``{id, seq, boot_epoch, kind, source, severity, pid, comm,
    container_id, run_id, detail, time_unix_ms, timestamp, gap}``; a ``gap`` row
    says events were missed there. Stored durably (at most 1000 per node, 30
    days). ``reachable: false`` means the node's agent could not be asked, which
    is not the same as having nothing to report.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.node_events.snapshot(node_id, limit, before_id, kind, node=node)


@router.get("/{node_id}/helper")
def get_node_helper(node_id: str) -> dict[str, Any]:
    """The node's privileged helper, one reading per unit.

    ``{units: [{unit, state, version, binary_sha256, protocol_version,
    capabilities, unavailable, detail, currency}], reason}``, ``currency`` being
    ``current``, ``out_of_date``, ``newer`` than shipped, ``unreported`` or
    empty (not running, or no helper packaged to compare against). ``serve`` and ``actions``
    are independent services and are reported separately; ``state`` is
    ``RUNNING``, ``STOPPED``, ``ABSENT``, ``INCOMPATIBLE``, ``REFUSED`` or
    ``UNKNOWN`` (an agent too old to ask, or a node that could not be asked,
    with the ``reason``: unknown is never reported as absent). Nothing here
    fails for a node without a helper.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    report = tools.helper.status(node)
    data = report.to_dict()
    # How each running unit stands against the helper this control plane ships.
    facts = tools.node_facts.facts_for(node.id)
    current, shipped = node_doctor.helper_standing(
        str(getattr(facts, "platform", "") or "")
    )
    named = {u.unit: u for u in report.units}
    for raw in data["units"]:
        raw["currency"] = helper_currency(named[raw["unit"]], current, shipped)
    # The control node has no login to install over: the command to run there.
    data["install_command"] = CONTROL_REMEDY if node.is_control_plane else ""
    return data


@router.post("/{node_id}/install")
async def install_node_agent(node_id: str, body: dict[str, Any] = Body(...)):
    """Install, enrol and start the agent on a registered node.

    The body carries the SSH user, how to authenticate (``password``, ``key``
    with an optional ``passphrase``, or ``control_plane_key``), an optional
    ``sudo_password`` for a node that needs one, and the
    ``host_key_fingerprint`` the operator confirmed. The answer is the
    installer's report: what was probed, what scope was chosen and why, every
    privileged call, and whether the agent has dialled home.
    """
    node = _peer_or_404(node_id)
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503,
            detail="the agent transport is not running, so no node can enrol",
        )
    try:
        request = onboarding.parse_request(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Discovery, a DNS lookup and an interface scan: off the event loop.
    control_host = request.control_host or await asyncio.to_thread(
        _control_address, node.address
    )
    if not control_host:
        raise HTTPException(
            status_code=400,
            detail=(
                "the control node has no address for the new node to dial; set "
                "one on the control plane's own entry, or pass control_host"
            ),
        )
    names = runtime.server.names
    if control_host.lower() not in names:
        # Refused here, before an agent is put on the node, rather than by
        # the node at enrolment with the agent already installed.
        raise HTTPException(
            status_code=400,
            detail=(
                f"the node would dial {control_host}, but this control plane's "
                "listener certificate is only valid for "
                f"{', '.join(names)}. The certificate is issued at startup for "
                "every address this machine had then; restart the control "
                "plane, or pass control_host as one of those names"
            ),
        )
    try:
        report = await onboarding.onboard(
            runtime.server,
            request,
            host=node.address,
            control_host=control_host,
            name=node.name or node.address,
            node_id=node.id,
        )
    except UnusableKey as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HostKeyDeclined as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExistingIdentity as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AuthFailed as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except Unreachable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except BootstrapError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    changes: dict[str, Any] = {"ssh_user": request.username}
    if report.get("connected"):
        changes["state"] = "healthy"
        changes["last_seen"] = datetime.now(timezone.utc).isoformat()
    tools.node_registry.update_node(node.id, **changes)
    report["node"] = _node_payload(tools.node_registry.get_node(node.id))
    return report


def _peer_or_404(node_id: str) -> Any:
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    if node.is_control_plane:
        raise HTTPException(
            status_code=400,
            detail="the control node runs its own agent; there is nothing to install",
        )
    if not node.address:
        raise HTTPException(status_code=400, detail=f"{node.name} has no address")
    return node


def _control_address(peer: str = "") -> str:
    """The address peers dial.

    The control plane's own registry entry when it has an agent of its own.
    With none (control-only) there is no such row, or a stale one, so it is
    the address discovery reports for this machine's route to the LAN when the
    listener certificate covers it, else a certificate name on the same /24 as
    ``peer``, the node being installed. Nothing else is guessed: with no match
    the answer is empty and the caller asks the operator. The choice and where
    it came from are logged.
    """
    address, source = _choose_control_address(peer)
    if address:
        logger.info("control address for an install: %s (%s)", address, source)
    return address


def _choose_control_address(peer: str = "") -> tuple[str, str]:
    if config.control_agent_enabled:
        control = tools.node_registry.self_node()
        address = str(getattr(control, "address", "") or "")
        if address:
            return address, "the control node's registry entry"
    # The address the route to the LAN uses is what a node can dial, and wins
    # when the listener certificate covers it (a node verifies the name it
    # dialled). Otherwise a certificate name on the peer's own subnet; an
    # address the certificate does not cover would fail the handshake.
    try:
        detected = str(tools.discovery.detect_local_ip() or "")
    except Exception:  # noqa: BLE001 — no address is a 400 for the caller
        detected = ""
    if ":" in detected:  # an IPv6 literal is no address to hand a node as-is
        detected = ""
    runtime = agent_runtime.current()
    names = [
        str(n) for n in getattr(getattr(runtime, "server", None), "names", ()) or ()
    ]
    if detected and detected in names:
        return detected, "the address discovery reports, covered by the certificate"
    peer_net = _subnet_of(peer)
    bridges: set[str] | None = None  # asked only if a name passes the cheap tests
    for name in names:
        try:
            ip = ipaddress.ip_address(name)
        except ValueError:
            continue
        if (
            ip.version == 4
            and peer_net is not None
            and ip in peer_net
            and not ip.is_loopback
            and not ip.is_link_local
            and ip not in _DOCKER_BRIDGE_NET
        ):
            if bridges is None:
                bridges = _bridge_addresses()
            if str(ip) not in bridges:
                return str(ip), "a listener certificate name on the node's subnet"
    return "", "no address found"


_DOCKER_BRIDGE_NET = ipaddress.ip_network("172.17.0.0/16")


def _subnet_of(peer: str) -> ipaddress.IPv4Network | None:
    """The /24 around ``peer``, an IPv4 literal or a hostname that resolves to one."""
    if not peer:
        return None
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        try:
            address = ipaddress.ip_address(socket.gethostbyname(peer))
        except (OSError, ValueError):
            return None
    if address.version != 4:
        return None
    return ipaddress.ip_network(f"{address}/24", strict=False)  # type: ignore[return-value]


def _bridge_addresses() -> set[str]:
    """Addresses on docker0, br-* and veth interfaces: the containers' side."""
    try:
        return {
            str(i.ip)
            for i in tools.discovery.detect_network_interfaces()
            if i.ip and str(i.name).startswith(("docker", "br-", "veth"))
        }
    except Exception:  # noqa: BLE001 — a courtesy filter, never a failure
        return set()


@router.post("/{node_id}/update")
async def update_node_agent(node_id: str):
    """Update a node's agent over its own stream — no SSH.

    The control plane sends the bundle it packages; the agent unpacks it,
    repoints ``current``, replies, and restarts onto it. SSH is only for the
    first bootstrap; a node that already runs an agent updates this way. The
    control node is refused: it runs its agent from the control-plane process
    and moves version with the package.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    if node.is_control_plane:
        raise HTTPException(
            status_code=400,
            detail="the control node runs its agent from the control-plane "
            "process; upgrade the package to move its version",
        )
    if agent_runtime.current() is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    report = await asyncio.to_thread(tools.agent_update.update_node, node)
    # The helper rides the same bundle: say where it stands, now.
    report["helper_update"] = await asyncio.to_thread(
        tools.agent_update.helper_after_update, node, report
    )
    return report


@router.post("/{node_id}/outbound-probe")
def probe_node_outbound(node_id: str):
    """Check now whether the node reaches the Hugging Face Hub and its registries.

    One ``HEAD`` of a small public file on the Hub endpoint and one ``GET /v2/``
    per registry host, with no credential and a short timeout. Runs whether or
    not a setting reads the fact: asking is the request. The answer is the
    node's, not inferred: a node that cannot be asked is a 502, never
    ``unreachable``.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    try:
        return tools.outbound.probe_node(node)
    except Exception as exc:  # noqa: BLE001 — the transport's own words
        text = str(exc)
        if "carries no op" in text:
            text = "this node's agent is too old to check; update it"
        raise HTTPException(
            status_code=502, detail=text or exc.__class__.__name__
        ) from exc


@router.get("/{node_id}/doctor")
async def diagnose_node(node_id: str):
    """Why is this node not working, read-only. Never changes anything.

    Everything the hub already knows is answered with no SSH; the checks that
    need the machine use the control plane's key, which every install leaves
    behind. A node with no SSH user in the registry is diagnosed on the agent
    channel alone — which is exactly the channel that is down when the doctor
    is most wanted, so the report says which checks it could not reach.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    if tools.node_registry.is_inert_control(node):
        raise HTTPException(
            status_code=409,
            detail=(
                "not connected: this control plane runs no agent of its own "
                "(control-only), so there is nothing to diagnose on it"
            ),
        )
    target = runtime.control_node_id if node.is_control_plane else node.id
    report = await node_doctor.diagnose(
        runtime.server,
        target,
        access=_doctor_access(node),
        connector=onboarding.connector_factory(),
        tunings=config.memory_node_tuning,
        auth_enabled=config.auth_enabled,
    )
    return {**report.to_dict(), "node_id": node.id}


@router.post("/{node_id}/doctor")
async def treat_node(node_id: str, body: dict[str, Any] = Body(default={})):
    """Diagnose, repair what is safely repairable, and check again.

    Each repair is carried out the way the node allows: through its privileged
    helper, over SSH with sudo, or reported as the line to run on that machine.
    The control node and a node with no SSH user are treated too (helper or
    line, never a login to itself); ``repairs[].via`` says which was used. Only
    ``fixable-here`` findings are acted on; re-enrolment and a dead disk are
    reported, never attempted. A disruptive helper repair runs only while
    sign-in is on. ``sudo_password`` is used for this call, only for an SSH
    step, and kept nowhere.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    if tools.node_registry.is_inert_control(node):
        raise HTTPException(
            status_code=409,
            detail=(
                "not connected: this control plane runs no agent of its own "
                "(control-only), so there is nothing to treat on it"
            ),
        )
    access = _doctor_access(node)
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    sudo_password = str(body.get("sudo_password") or "") or None
    apply = _tuning_ids(body, "apply", extra=(HELPER_INSTALL,))
    install_helper = HELPER_INSTALL in apply
    apply = [i for i in apply if i != HELPER_INSTALL]
    restore = _tuning_ids(body, "restore")

    async def sudo(_question: str) -> str | None:
        return sudo_password

    target = runtime.control_node_id if node.is_control_plane else node.id
    try:
        report = await node_doctor.treat(
            runtime.server,
            target,
            access=access,
            connector=onboarding.connector_factory(),
            sudo_password_prompt=sudo,
            tunings=config.memory_node_tuning,
            apply=apply,
            restore=restore,
            install_helper=install_helper,
            auth_enabled=config.auth_enabled,
        )
    except BootstrapError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {**report.to_dict(), "node_id": node.id}


#: Named in a treat's ``apply``, it asks for the helper's install (#303).
HELPER_INSTALL = "helper"


def _tuning_ids(
    body: dict[str, Any], key: str, extra: tuple[str, ...] = ()
) -> list[str]:
    """The node clean-ups a treat names, refused if any is not in the catalogue.

    Naming one is the only way one is changed, so an id this build does not
    know is an error, never silently dropped.
    """
    ids = body.get(key) or []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(status_code=400, detail=f"'{key}' must be a list of ids")
    unknown = sorted(set(ids) - set(node_tuning.TUNING_IDS) - set(extra))
    if unknown:
        raise HTTPException(
            status_code=400, detail=f"Unknown node clean-up(s): {', '.join(unknown)}"
        )
    return ids


def _doctor_access(node: Any) -> Any | None:
    """How the doctor logs in, or ``None`` for agent-channel-only checks."""
    from spark_pulse.agent.bootstrap import NodeAccess

    if node.is_control_plane or not node.address or not node.ssh_user:
        return None
    return NodeAccess(host=node.address, username=node.ssh_user)


@router.delete("/{node_id}")
def remove_node(node_id: str):
    """Forget a node.

    This is *forget* — it drops what we know about a machine that is already
    gone. Wiping a node's identity and uninstalling its agent while keeping
    that identity are separate actions, and they arrive with the agent.
    """
    try:
        node = tools.node_registry.remove_node(node_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    tools.agent_update.forget_node(node_id)
    try:
        # Its timeline and cursor go with it: a node enrolled again later is
        # a new machine, not a continuation of this one's history.
        tools.node_events.forget(node_id)
    except Exception:  # noqa: BLE001 — forgetting history must not undo the removal
        logger.exception("could not forget the events of node %s", node_id)
    return {"removed": True, "node": _node_payload(node)}
