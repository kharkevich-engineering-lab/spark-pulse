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
import threading
import ipaddress
import logging
import socket
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request

from spark_pulse import tools
from spark_pulse.tools import leadership
from spark_pulse.agent import doctor as node_doctor
from spark_pulse.agent import helper_pb2
from spark_pulse.agent import known_issues
from spark_pulse.agent import node_tuning
from spark_pulse.agent import join as agent_join
from spark_pulse.agent import onboarding
from spark_pulse.agent.doctor_checks import helper_currency
from spark_pulse.agent import runtime as agent_runtime
from spark_pulse.agent.bootstrap import ExistingIdentity
from spark_pulse.agent.errors import (
    NodeOperationError,
    NodeUnreachable,
    UnreachableReason,
    agent_too_old,
)
from spark_pulse.config import config
from spark_pulse.tools.metric_history import RETENTION_SECONDS
from spark_pulse.agent.bootstrap_transport import (
    AuthFailed,
    BootstrapError,
    HostKeyDeclined,
    Unreachable,
    UnusableKey,
)

logger = logging.getLogger(__name__)

#: Seconds the dialog waits on the history write of a read before answering.
HISTORY_WRITE_SECONDS = 2.0

#: Seconds an off-request history write may run before it is given up on.
HISTORY_WRITE_LIMIT_SECONDS = 30

#: Nodes whose history write of a read has not finished yet.
_HISTORY_PENDING: set[str] = set()

#: The latest reading that arrived while a write for its node was pending;
#: it is written when that one finishes, so a changed reading is never dropped.
_HISTORY_QUEUED: dict[str, tuple[dict[str, Any], dict[str, str], object]] = {}


_HISTORY_LOCKS: dict[str, threading.Lock] = {}

#: Per node: the sequence number handed to the latest reading queued, and the
#: highest one already written. A lock is not FIFO, so a reading that gets it
#: after a newer one has been written is skipped rather than committed last.
_HISTORY_SEQ: dict[str, int] = {}
_HISTORY_WRITTEN: dict[str, int] = {}

#: Per node: the generation a reading was taken under. Removing the node drops
#: it, so a reading in flight across the removal no longer matches and writes
#: nothing, however late it lands.
_HISTORY_GEN: dict[str, object] = {}

#: Guards every map above. Held only for dictionary work, never across a write,
#: so a stuck database cannot hold up a node's removal.
_HISTORY_GUARD = threading.Lock()


def _history_generation(node_id: str) -> object:
    """The node's current generation, minted on first use."""
    with _HISTORY_GUARD:
        return _HISTORY_GEN.setdefault(node_id, object())


def _drop_history_generation(node_id: str, gen: object) -> None:
    """Forget a generation minted for a node that turned out not to exist."""
    with _HISTORY_GUARD:
        if _HISTORY_GEN.get(node_id) is gen:
            del _HISTORY_GEN[node_id]


def _write_history(
    node_id: str,
    payload: dict[str, Any],
    caller: dict[str, str],
    seq: int,
    gen: object,
):
    """The write itself, one at a time per node and never older over newer."""
    with _HISTORY_GUARD:
        # A node removed since the reading was taken has no history to add to.
        if _HISTORY_GEN.get(node_id) is not gen:
            return
        lock = _HISTORY_LOCKS.setdefault(node_id, threading.Lock())
    with lock:
        with _HISTORY_GUARD:
            if _HISTORY_GEN.get(node_id) is not gen:
                return
            if seq < _HISTORY_WRITTEN.get(node_id, 0):
                return

        def still_current() -> bool:
            with _HISTORY_GUARD:
                return _HISTORY_GEN.get(node_id) is gen

        # Removed while this row was being written: the removal's own forget
        # may have run first, so this row goes the same way, deleted under the
        # history's own lock. Only this row: a node enrolled again under the
        # id keeps its own.
        tools.doctor_history.record_diagnose(
            node_id, payload, still_current=still_current, **caller
        )
        with _HISTORY_GUARD:
            if _HISTORY_GEN.get(node_id) is gen:
                _HISTORY_WRITTEN[node_id] = seq


def _forget_history_writes(node_id: str) -> None:
    """Drop a removed node's entries so the maps do not grow with every id seen.

    It never waits on a write in progress: that write finds its generation gone
    and removes what it wrote."""
    with _HISTORY_GUARD:
        _HISTORY_GEN.pop(node_id, None)
        _HISTORY_QUEUED.pop(node_id, None)
        _HISTORY_SEQ.pop(node_id, None)
        _HISTORY_WRITTEN.pop(node_id, None)
        _HISTORY_LOCKS.pop(node_id, None)


def _done_future() -> "asyncio.Future[None]":
    done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    done.set_result(None)
    return done


def _start_history_write(
    node_id: str,
    payload: dict[str, Any],
    caller: dict[str, str],
    gen: object | None = None,
) -> "asyncio.Future[None]":
    """Write one reading off the request; on finishing, write the queued one.

    ``gen`` is the generation the reading was taken under (the current one if
    not given); a node removed since then gets nothing written."""
    if gen is None:
        gen = _history_generation(node_id)
    with _HISTORY_GUARD:
        if _HISTORY_GEN.get(node_id) is not gen:
            return _done_future()
        _HISTORY_PENDING.add(node_id)
        seq = _HISTORY_SEQ[node_id] = _HISTORY_SEQ.get(node_id, 0) + 1
    write = asyncio.ensure_future(
        asyncio.to_thread(_write_history, node_id, payload, caller, seq, gen)
    )
    # The limit only reports: the slot is released when the thread has finished.
    watchdog = asyncio.get_running_loop().call_later(
        HISTORY_WRITE_LIMIT_SECONDS,
        lambda: logger.warning(
            "the doctor's history write for %s is still running after %ds",
            node_id,
            HISTORY_WRITE_LIMIT_SECONDS,
        ),
    )

    def _done(f: "asyncio.Future[None]") -> None:
        watchdog.cancel()
        with _HISTORY_GUARD:
            _HISTORY_PENDING.discard(node_id)
            queued = _HISTORY_QUEUED.pop(node_id, None)
        # A cancelled write still hands over to the queued, newer reading.
        if not f.cancelled() and f.exception() is not None:
            logger.warning(
                "the doctor's history write for %s failed: %r", node_id, f.exception()
            )
        if queued is not None:
            _start_history_write(node_id, *queued)

    write.add_done_callback(_done)
    return write


router = APIRouter(prefix="/api/nodes", tags=["nodes"])


def _node_payload(
    node: Any, health_rows: dict[str, Any] | None = None, with_health: bool = True
) -> dict[str, Any]:
    """The record, with what the agent transport knows laid over it.

    The registry's ``state`` is what was last *written*; the hub knows what is
    true now. When the transport is up and the node is enrolled, ``state`` is
    the hub's liveness, and ``agent`` says whether the machine has an agent at
    all — which is the difference between "add one" and "it is down".
    """
    data = node.to_dict()
    # What the health sweep last found (#271): "" before the first sweep, else
    # ok, warn or broken. A broken light finding marks the node warn on the
    # list, never offline: the hub's liveness is `state`.
    # A health read that fails leaves the field out; it never fails a listing.
    if with_health:
        try:
            data["health"] = tools.node_health.worst_status(node.id, health_rows)
        except Exception:  # noqa: BLE001
            logger.debug("could not read the health of %s", node.id, exc_info=True)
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
    facts = tools.node_facts.facts_for(node.id)
    # `linux/arm64`, `darwin/arm64`; empty for a node that never said.
    data["platform"] = tools.node_facts.platform_of(node.id)
    data["outbound"] = tools.outbound.reach_payload(
        facts,
        received_age=tools.node_facts.facts_age(node.id),
    )
    runtime = agent_runtime.current()
    if runtime is None:
        data["agent"] = {"enrolled": False, "connected": False}
        return data
    node_id = runtime.control_node_id if node.is_control_plane else node.id
    entry = runtime.server.ledger.get(node_id) if node_id else None
    if entry is not None and entry.state == "awaiting_approval":
        # Enrolled with a join token and not admitted (#282): it holds an
        # identity but is not connected, not schedulable and not offered work.
        data["state"] = "awaiting_approval"
        data["schedulable"] = False
        data["agent"] = {"enrolled": True, "connected": False}
        data["awaiting"] = agent_join.awaiting_payload(entry)
        return data
    enrolled = entry is not None
    if not leadership.is_leader():
        # A standby holds no agent streams, so the hub would call every node
        # dead. It does not know: the registry's last reading stands, and the
        # page says the leader is the one that can tell.
        data["agent"] = {"enrolled": enrolled, "connected": False, "standby": True}
        return data
    connection = runtime.hub.get(node_id) if enrolled else None
    data["agent"] = {
        "enrolled": enrolled,
        "connected": connection is not None,
        **_agent_currency(connection, node_id),
        "runtime": _container_runtime(connection),
    }
    # `current` | `pending` | `unavailable: <reason>` (#302), read from the live units
    # of a connected node, else the last look (absent until there was one).
    data["helper_update"] = (
        tools.agent_update.helper_state_now(node)
        if connection is not None
        else tools.agent_update.helper_update_state(node_id)
    )
    # Whether somebody is bringing that `pending` helper along.
    data["helper_updating"] = tools.agent_update.helper_updating(
        node_id, data["helper_update"]
    )
    # With `pending`: which helper units are still on an older build (#374).
    data["helper_units_behind"] = (
        tools.agent_update.helper_units_behind_now(node)
        if data["helper_update"] == "pending" and connection is not None
        else []
    )
    if enrolled:
        data["state"] = runtime.hub.liveness(node_id).value
    return data


def _agent_currency(connection: Any | None, node_id: str = "") -> dict[str, Any]:
    """What the node runs against what this control plane ships.

    ``current`` is decided from the binary's digest when the agent reports
    one — bytes cannot lie about which build they are — and from the
    version string only for an agent too old to report a digest. ``None``
    when there is no connection to ask.
    """
    from spark_pulse.agent.bundle import is_current
    from spark_pulse.version import __version__

    if connection is None:
        return {
            "version": "",
            "current": None,
            "control_plane_version": __version__,
            "rolled_back": "",
            # An agent restarting onto a pushed build is not on the wire.
            "updating": tools.agent_update.agent_updating(node_id, None),
        }
    version = str(connection.agent_version or connection.facts.agent_version or "")
    digest = str(getattr(connection.facts, "binary_sha256", "") or "")
    if digest:
        platform = str(getattr(connection.facts, "platform", "") or "")
        current = is_current(digest, platform)
    else:
        current = bool(version) and version == __version__
    rolled_back = tools.agent_update.rolled_back_reason(connection.facts)
    return {
        "version": version,
        "current": current,
        "control_plane_version": __version__,
        # Why the release is not pushed (`needs a look: ...`), empty when it is.
        "rolled_back": rolled_back,
        # On its way to the shipped build: pushed and restarting, or behind
        # with the sweep about to push. An outdated agent nobody is moving, or
        # whose push failed, reads false, and that one is the operator's.
        "updating": tools.agent_update.agent_updating(node_id, current, rolled_back),
    }


def _container_runtime(connection: Any | None) -> dict[str, Any] | None:
    """The container runtime the node's agent reports (#166).

    ``None`` without a connection to ask. ``name`` is empty when the agent
    is too old to say, or when no daemon answered it — unknown, which is not
    the same as Docker. ``unknown`` is the agent's reason when the daemon took
    the connection and did not answer in time.
    """
    if connection is None:
        return None
    facts = connection.facts
    return {
        "name": str(getattr(facts, "container_runtime", "") or ""),
        "version": str(getattr(facts, "runtime_version", "") or ""),
        "rootless": bool(getattr(facts, "rootless", False)),
        # Why the runtime could not be read just now; with an empty ``name`` it
        # is unknown, which is not "no container runtime".
        "unknown": str(getattr(facts, "container_runtime_unknown", "") or ""),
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
    # registry-all: only marks addresses already registered; own addresses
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


#: A join token's lifetime: short, because it is a credential. The default is
#: long enough to walk to the machine and paste a command.
JOIN_TTL_DEFAULT = 900
JOIN_TTL_MIN = 60
JOIN_TTL_MAX = 3600


@router.post("/join-tokens")
def mint_join_token(request: Request, body: dict[str, Any] = Body(...)):
    """Mint a single-use join token and the command that spends it (#282).

    The token is returned here, once, and never again: only its hash is kept.
    Declared before the ``/{node_id}`` routes so ``join-tokens`` is not a node.
    """
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503,
            detail="the agent transport is not running, so no node can join",
        )
    name = str(body.get("name") or "").strip()
    if not name or len(name) > 64 or any(c in name for c in "\r\n\x00"):
        raise HTTPException(
            status_code=400,
            detail="name the node: one line, 64 characters at most",
        )
    try:
        ttl = int(body.get("ttl_seconds", JOIN_TTL_DEFAULT))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="ttl_seconds is a number") from exc
    if not JOIN_TTL_MIN <= ttl <= JOIN_TTL_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"ttl_seconds must be {JOIN_TTL_MIN} to {JOIN_TTL_MAX}",
        )
    flags: dict[str, bool] = {}
    for key in ("preapproved", "sudoers", "helper", "boot"):
        value = body.get(key, False)
        if not isinstance(value, bool):
            raise HTTPException(status_code=400, detail=f"{key} is true or false")
        flags[key] = value
    preapproved = flags["preapproved"]
    if preapproved and not config.auth_enabled:
        # With auth off the API answers every caller on the LAN, so a
        # pre-approved token would let any of them enrol a node in one step.
        raise HTTPException(
            status_code=400,
            detail=(
                "a pre-approved join needs auth_enabled: with sign-in off, "
                "anyone who can reach this API counts as the operator, so a "
                "node must wait for approval"
            ),
        )

    server = runtime.server
    # Everything the command needs but the token is worked out first: a failure
    # here costs nothing, where one after minting would leave a live credential
    # nobody was given.
    host = _control_address()
    if not host or _is_loopback(host):
        # Never the URL the browser used (often localhost): a node cannot dial it.
        raise HTTPException(
            status_code=400,
            detail=(
                "the control node has no address a new node can dial; set one "
                "on the control plane's own entry (Nodes, the control node)"
            ),
        )
    from spark_pulse.tools import is_simulation

    bundles = agent_join.bundle_hashes()
    binaries = agent_join.binary_hashes()
    if not bundles and is_simulation():
        # Simulation packages no agent binary and runs no installer: the
        # command is shown, never run, so stub hashes keep Join usable.
        bundles = {
            "aarch64-unknown-linux-musl": "0" * 64,
            "x86_64-unknown-linux-musl": "1" * 64,
        }
        binaries = {
            "aarch64-unknown-linux-musl": "2" * 64,
            "x86_64-unknown-linux-musl": "3" * 64,
        }
    if not bundles:
        raise HTTPException(
            status_code=503,
            detail=(
                "this control plane packages no agent binary, so a joining node "
                "would have nothing to install; install a release build"
            ),
        )
    if host.lower() not in server.names:
        # Refused, not warned: the node verifies the name it dials and would
        # fail the handshake with the token already minted.
        raise HTTPException(
            status_code=400,
            detail=(
                f"the listener certificate does not cover {host} (it covers "
                f"{', '.join(server.names)}); restart the control plane so it "
                "is issued for this address"
            ),
        )
    secret = server.mint_token(name, ttl=ttl, preapproved=preapproved, join=True)
    try:
        token = agent_join.format_token(server.trust_bundle_pin, secret)
        asyncio.run_coroutine_threadsafe(
            server.hold_enrollment(ttl), runtime.loop
        ).result(timeout=15)
        command = agent_join.join_command(
            web_url=_web_url(request, host, list(server.names)),
            control=agent_join.host_port(host, server.session_port),
            enroll_targets=agent_join.host_port(host, server.enrollment_port),
            ca_pin=server.trust_bundle_pin,
            bundles=bundles,
            binaries=binaries,
            sudoers=flags["sudoers"],
            helper=flags["helper"],
            boot=flags["boot"],
        )
    except Exception as exc:  # noqa: BLE001 - the token is useless without it
        server.revoke_token(secret)
        try:
            # The hold set before the failure would keep the listener open for
            # the token's whole life: look again now that it is gone.
            asyncio.run_coroutine_threadsafe(
                server.release_if_idle(), runtime.loop
            ).result(timeout=15)
        except Exception:  # noqa: BLE001 - best effort, the failure is reported below
            logger.exception("could not release the enrolment listener")
        logger.exception("could not prepare a join token")
        raise HTTPException(
            status_code=503, detail="the join command could not be prepared"
        ) from exc
    if is_simulation() and name.startswith("sim-"):
        from spark_pulse.mock import agent_node as sim_node

        asyncio.run_coroutine_threadsafe(
            sim_node.simulate_join(server, token, name), runtime.loop
        )
    return {
        "name": name,
        "id": server.ledger.token_id_of(secret),
        "token": token,
        "ca_pin": server.trust_bundle_pin,
        "expires_at": datetime.fromtimestamp(
            time.time() + ttl, tz=timezone.utc
        ).isoformat(),
        "preapproved": preapproved,
        "command": command,
        "bundles": bundles,
        "warning": None,
    }


@router.delete("/join-tokens/{token_id}")
def revoke_join_token(token_id: str):
    """End a join token that nobody has used yet (#282).

    Declared before ``DELETE /{node_id}`` so ``join-tokens`` is not a node.
    """
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    revoked = runtime.server.ledger.revoke_join_token(token_id)
    if revoked is None:
        raise HTTPException(status_code=404, detail="No such join token")
    if revoked is False:
        raise HTTPException(
            status_code=409, detail="that join token is already used or expired"
        )
    # The hold set at minting would keep the listener open until the token's
    # expiry: look again now that it is gone.
    asyncio.run_coroutine_threadsafe(
        runtime.server.release_if_idle(), runtime.loop
    ).result(timeout=15)
    return {"revoked": True}


@router.get("")
def list_nodes():
    """Every registered node, control plane first."""
    try:
        rows: dict[str, Any] | None = tools.node_health.all_health()
    except Exception:  # noqa: BLE001 — a listing without health beats no listing
        logger.debug("could not read the nodes' health", exc_info=True)
        rows = None
    # registry-all: the listing; _node_payload reports an inert control row
    # and an awaiting node as what they are (not connected, not schedulable).
    records = tools.node_registry.list_nodes()
    return [_node_payload(n, rows, with_health=rows is not None) for n in records]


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
    if "state" in body:
        # Only a join, an admit and a deny move a node into or out of awaiting
        # approval; a PATCH that did either would skip the human decision.
        current = tools.node_registry.get_node(node_id)
        if body.get("state") == "awaiting_approval" or (
            current is not None and current.state == "awaiting_approval"
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "a node's approval state changes only by joining, "
                    "admitting or denying it"
                ),
            )
    if body.get("schedulable") is False:
        others = [
            n
            for n in tools.node_facts.without_macs(
                tools.node_registry.schedulable_of(tools.node_registry.list_nodes())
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
    node = _reachable_or_404(node_id)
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
        le=RETENTION_SECONDS,
        description="Seconds of history, at most 30 days",
    ),
    since: float | None = Query(
        None, description="Unix seconds: return only readings newer than this"
    ),
) -> dict[str, Any]:
    """Memory pressure on one node: PSI and the reclaim counters.

    ``{available, reason, detail, series}`` — the shape of the engine metrics
    route. Up to an hour is the readings themselves, one every five seconds; a
    longer window, or one that reaches back past a restart, is points of
    ``step_seconds``: each a mean, with the ``low`` and the ``peak`` beside it.
    ``since`` returns only the readings newer than it, so a page loads the hour
    once and then polls for the difference.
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
    q: str | None = Query(
        None,
        max_length=200,
        description="Only events holding every one of these words: in the kind, "
        "process, pid, container, run, detail or UTC time",
    ),
) -> dict[str, Any]:
    """What the node's host reported, newest first: Xid, OOM kills, stalls.

    ``{node_id, events, total, offset, limit, next_before_id, reachable,
    reason, detail}``; send ``next_before_id`` back as ``before_id`` for the
    next page. ``total`` counts what ``kind`` and ``q`` keep, and ``offset``
    how many of those are newer than this page. Each event
    is ``{id, seq, boot_epoch, kind, source, severity, pid, comm,
    container_id, run_id, detail, time_unix_ms, timestamp, gap}``; a ``gap`` row
    says events were missed there. Stored durably (at most 1000 per node, 30
    days). ``reachable: false`` means the node's agent could not be asked, which
    is not the same as having nothing to report. ``sources`` says, per source
    that can, whether it is watching (``[{source, available, reason}]``; the GPU
    sensor's Xid watcher is ``sensor``): ``available: false`` is no events
    *and* a reason, never a quiet node.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.node_events.snapshot(node_id, limit, before_id, kind, node=node, q=q)


@router.get("/{node_id}/health")
def get_node_health(node_id: str) -> dict[str, Any]:
    """What the health sweep last found on a node (#271): the doctor's light
    checks, read through the node's agent on an interval, nothing repaired.

    ``{node_id, findings, checked_at, stale, reason, swept}``. ``stale`` says
    the node could not be asked at the last sweep and these are its previous
    findings (``reason`` says why), never a clean bill. ``swept: false`` is a
    node that has not been swept yet (the sweep is off, or has not come round).
    A finding is the doctor's own, so the repair is on the node's doctor.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.node_health.health_of(node.id)


@router.get("/{node_id}/helper")
def get_node_helper(node_id: str) -> dict[str, Any]:
    """The node's privileged helper, one reading per unit.

    ``{units: [{unit, state, version, binary_sha256, protocol_version,
    capabilities, unavailable, detail, update_mode, currency}], reason}``,
    ``update_mode`` being how the helper would accept an update (``signed``,
    ``unsigned`` while release signing is not in place and root's
    ``allow_unsigned_updates`` is on, ``unavailable``, or empty from a helper
    that does not say), ``currency`` being
    ``current``, ``out_of_date``, ``newer`` than shipped, ``unreported`` or
    empty (not running, or no helper packaged to compare against). ``serve`` and ``actions``
    are independent services and are reported separately; ``state`` is
    ``RUNNING``, ``STOPPED``, ``ABSENT``, ``INCOMPATIBLE``, ``REFUSED`` or
    ``UNKNOWN`` (an agent too old to ask, or a node that could not be asked,
    with the ``reason``: unknown is never reported as absent). Nothing here
    fails for a node without a helper. A Mac has the one unit, ``actions``.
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
        # Not a 401: that is this app's own session, and the page would sign out.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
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


@router.post("/{node_id}/gpu-wired-limit")
def set_gpu_wired_limit(
    node_id: str, limit_mb: int = Body(..., embed=True, ge=0, le=2**32 - 1)
) -> dict[str, Any]:
    """Set how much of a Mac's memory its GPU may keep (``iogpu.wired_limit_mb``).

    ``limit_mb`` of 0 gives the choice back to macOS. The node's helper sets it,
    holds the bounds (half the memory to all but the larger of 3 GiB and an
    eighth of it) and applies it again after a reboot. Answers ``{limit_mb}`` as
    read back. 400 for a node that is not a Mac or a figure out of bounds, 409
    when the helper cannot be asked, 502 when the node or the helper did not
    answer; the limit may then have been set.
    """
    node = _reachable_or_404(node_id)
    if not tools.node_facts.is_mac(node.id):
        raise HTTPException(
            status_code=400, detail="only a Mac has a GPU memory limit to set"
        )
    try:
        reply = tools.helper.invoke(
            node, helper_pb2.SetGpuWiredLimit(limit_mb=limit_mb)
        )
    except tools.helper.HelperRefused as exc:
        bad = exc.kind == "INVALID_ARGUMENT"
        raise HTTPException(
            status_code=400 if bad else 409, detail=exc.detail or str(exc)
        ) from exc
    except tools.helper.HelperOutcomeUnknown as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{exc}; the limit may have been set, so read it again before retrying",
        ) from exc
    except (tools.helper.HelperError, NodeOperationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except NodeUnreachable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"limit_mb": int(reply.limit_mb)}


#: The lowest graphics clock limit offered, and the one recommended. The ceiling
#: is the GPU's own (`clocks.max.gr`), which the node's helper reads.
GPU_CLOCK_MIN_MHZ = 1400
GPU_CLOCK_RECOMMENDED_MHZ = 2200


def _optional(reply: Any, field: str) -> bool | None:
    """A field that is only present when it was read, or ``None``."""
    try:
        return bool(getattr(reply, field)) if reply.HasField(field) else None
    except ValueError:  # a reply whose fields are always present (the set)
        return bool(getattr(reply, field))


def _measuring(node_id: str) -> bool:
    """Whether a before-and-after measurement is running on a run that spans this node."""
    try:
        return tools.setting_trials.running_on(node_id) is not None
    except Exception:  # noqa: BLE001 - unread is not refused
        return False


def _gpu_clock_payload(reply: Any, node_id: str = "") -> dict[str, Any]:
    return {
        # A measurement changes this setting: while it runs, nobody else does.
        "measuring": bool(node_id) and _measuring(node_id),
        "supported": True,
        "reason": "",
        "detail": "",
        "limit_mhz": int(reply.limit_mhz),
        "max_mhz": int(reply.max_mhz),
        # Absent from the reply when systemd did not answer: null, not false.
        "persisted": _optional(reply, "persisted"),
        "active": _optional(reply, "active"),
        "min_mhz": GPU_CLOCK_MIN_MHZ,
        "recommended_mhz": GPU_CLOCK_RECOMMENDED_MHZ,
    }


def _gpu_clock_unsupported(reason: str, detail: str = "") -> dict[str, Any]:
    return {
        "measuring": False,
        "supported": False,
        "reason": reason,
        "detail": detail,
        "limit_mhz": None,
        "max_mhz": None,
        "persisted": None,
        "active": None,
        "min_mhz": GPU_CLOCK_MIN_MHZ,
        "recommended_mhz": GPU_CLOCK_RECOMMENDED_MHZ,
    }


@router.get("/{node_id}/gpu-clock-limit")
def get_gpu_clock_limit(node_id: str) -> dict[str, Any]:
    """The graphics clock limit a node's helper holds, and what it can be set to.

    ``{supported, reason, detail, limit_mhz, max_mhz, persisted, min_mhz,
    recommended_mhz}``. ``limit_mhz`` is 0 for none; it is the limit this app
    set (kept in a unit on the node), because the driver reports no locked clock
    and a limit set by hand cannot be seen. When it cannot be read ``supported``
    is false and ``reason`` says why: ``no_helper``, ``helper_down``,
    ``helper_old`` (it does not know the action), ``not_linux`` (a Mac), ``no_gpu``, ``unreachable`` or
    ``failed`` (with ``detail``). Never an error for a node that has none.
    """
    node = _reachable_or_404(node_id)
    try:
        reply = tools.helper.invoke(node, helper_pb2.GetGpuClockLimit())
    except tools.helper.HelperUnavailable as exc:
        absent = exc.state in ("ABSENT", "UNKNOWN")
        return _gpu_clock_unsupported("no_helper" if absent else "helper_down")
    except tools.helper.HelperRefused as exc:
        if "not an action of this platform" in exc.detail:
            return _gpu_clock_unsupported("not_linux")
        if exc.kind in ("UNSUPPORTED", "INVALID_ARGUMENT"):
            return _gpu_clock_unsupported("helper_old")
        if "nvidia-smi is missing" in exc.detail:
            return _gpu_clock_unsupported("no_gpu")
        return _gpu_clock_unsupported("failed", exc.detail or str(exc))
    except (tools.helper.HelperError, NodeOperationError, NodeUnreachable):
        return _gpu_clock_unsupported("unreachable")
    return _gpu_clock_payload(reply, node_id)


@router.post("/{node_id}/gpu-clock-limit")
def set_gpu_clock_limit(
    node_id: str, max_mhz: int = Body(..., embed=True, ge=0, le=10_000)
) -> dict[str, Any]:
    """Limit a GB10's graphics clock, or take the limit away with 0.

    The node's helper sets it (``nvidia-smi -lgc``), keeps it across a reboot in
    one unit, and takes both away again for 0. It holds the bounds: 1400 MHz up
    to the GPU's own maximum. Nothing sets a limit but this request. Answers the
    same as the read. 400 for a figure out of bounds or a GPU that is not a GB10 (0 is allowed anywhere), 409 when the helper cannot
    be asked, changed the node only in part or a measurement is running on it (or on a node of its run), 502 when the node or the helper
    did not answer; the limit may then have been set.
    """
    node = _reachable_or_404(node_id)
    if _measuring(node_id):
        # The measurement's next leg would overwrite it, silently.
        raise HTTPException(status_code=409, detail=tools.setting_trials.MEASURING)
    if max_mhz:
        # Only a GB10 is offered a limit; taking one away is allowed anywhere.
        # A GPU the control plane has not read is left to the helper, which
        # names the GPUs itself and refuses the same way.
        try:
            names = [
                str(g.get("name", ""))
                for g in tools.node_stats.for_node(node).get("gpu", [])
            ]
        except Exception:  # noqa: BLE001 - unread, so the helper decides
            names = []
        if names and not any("GB10" in name for name in names):
            raise HTTPException(
                status_code=400,
                detail="this node's GPU is not a GB10: a limit is only offered on a GB10",
            )
    try:
        reply = tools.helper.invoke(node, helper_pb2.SetGpuClockLimit(max_mhz=max_mhz))
    except tools.helper.HelperRefused as exc:
        bad = exc.kind == "INVALID_ARGUMENT"
        raise HTTPException(
            status_code=400 if bad else 409, detail=exc.detail or str(exc)
        ) from exc
    except tools.helper.HelperOutcomeUnknown as exc:
        raise HTTPException(
            status_code=502,
            detail=f"{exc}; the limit may have been set, so read it again before retrying",
        ) from exc
    except (tools.helper.HelperError, NodeOperationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except NodeUnreachable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # The limit is now the person's own, and a value cannot be told from a
    # measurement's: no measurement may put it back.
    try:
        tools.setting_trials.forget_owed(node_id)
    except Exception:  # noqa: BLE001 - the limit is set either way
        logger.exception("could not clear a measurement's debt on %s", node_id)
    return _gpu_clock_payload(reply, node_id)


@router.post("/{node_id}/memory/tidy")
def tidy_node_memory(node_id: str) -> dict[str, Any]:
    """Drop the page cache and compact free memory on one node, now.

    The agent's own ``CompactMemory``: the helper first, the sudo rule second.
    ``{status, did, via, detail, seconds, before, after, runs}``: ``status`` is
    ``tidied``, ``failed`` or ``not_confirmed`` (the helper took the request and
    did not answer, so the write may have happened); ``before`` and ``after``
    are ``{free_bytes, unbroken_bytes, unbroken_percent, largest_block_bytes}``
    over blocks of 1 MiB or more, ``null`` when the agent gave no reading;
    ``runs`` names the runs on the node, which feel the cache drop (builds and
    model loads read from disk again for a while) and may pause briefly. One at
    a time per node (409), 400 for a Mac. A failure is an answer, not an error.
    """
    node = _reachable_or_404(node_id)
    try:
        return tools.memory_tidy.tidy(node)
    except tools.memory_tidy.TidyBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except tools.memory_tidy.TidyUnsupported as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{node_id}/helper/install")
async def install_node_helper(
    node_id: str, request: Request, body: dict[str, Any] = Body(...)
) -> dict[str, Any]:
    """Install or reinstall the privileged helper on a node over SSH.

    For a helper that is missing, stopped, or cannot update itself, on any node
    including the control node. The body is the agent install's
    (``username``, ``auth``, its secret, ``sudo_password``, and the
    ``host_key_fingerprint`` the operator confirmed); the login password is
    tried for sudo when no ``sudo_password`` is given. ``force_helper``
    reinstalls over a current or newer helper. Secrets are used for this call
    and kept nowhere. Answers ``{status, reason, refused, version, notes,
    concessions}``: ``installed``, ``unchanged``, ``skipped`` or ``failed``.
    """
    node = _reachable_or_404(node_id)
    if tools.node_registry.is_inert_control(node):
        raise HTTPException(
            status_code=409,
            detail="this control plane runs no agent of its own (control-only), "
            "so there is nothing a helper would serve",
        )
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    try:
        login = onboarding.parse_request(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    secrets = [s for s in (login.password, login.sudo_password, login.passphrase) if s]
    release = tools.agent_update.claim_helper(node.id)
    if release is None:
        raise HTTPException(
            status_code=409,
            detail="this node's helper is being updated right now; try again shortly",
        )
    try:
        target = runtime.control_node_id if node.is_control_plane else node.id
        outcome = await onboarding.install_helper_on(
            runtime.server,
            login,
            host=node.address,
            agent_user=await node_doctor.agent_user_of(runtime.server, target),
        )
    except UnusableKey as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except BootstrapError as exc:
        refused = isinstance(exc, (HostKeyDeclined, AuthFailed))
        # An attempt at a root install is in the history whether or not it ran.
        await asyncio.to_thread(
            tools.doctor_history.record_treat_failure,
            node.id,
            f"helper install: {exc}",
            scrub=secrets,
            touched=not refused,
            **_caller(request),
        )
        tools.doctor_history.publish(node.id, "helper install failed")
        # Never a 401 for a refused login: that is this app's own session, and
        # the page would sign out.
        status = 409 if isinstance(exc, HostKeyDeclined) else 422 if refused else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    finally:
        release()
    if outcome["status"] == "installed":
        # What the updater remembered was about the helper that was replaced.
        tools.agent_update.forget_node(node.id)
    await asyncio.to_thread(
        tools.doctor_history.record_treat,
        node.id,
        {
            "repairs": [
                {
                    "check": "helper",
                    "action": "install the helper",
                    "applied": outcome["status"] in ("installed", "unchanged"),
                    "detail": f"helper {outcome['status']}"
                    + (f": {outcome['reason']}" if outcome["reason"] else ""),
                    "via": "ssh",
                }
            ]
        },
        scrub=secrets,
        **_caller(request),
    )
    tools.doctor_history.publish(node.id, "helper install")
    return outcome


def _refuse_awaiting(node: Any) -> None:
    """An awaiting node has no standing yet: nothing is done to it but admit
    or deny (an install would hand an unadmitted identity a second way in)."""
    if getattr(node, "state", "") == "awaiting_approval":
        raise HTTPException(
            status_code=409,
            detail="awaiting approval: admit or deny it first",
        )


def _reachable_or_404(node_id: str) -> Any:
    """An admitted node with an address to log in to, the control node included."""
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    _refuse_awaiting(node)
    if not node.address:
        raise HTTPException(status_code=400, detail=f"{node.name} has no address")
    return node


def _peer_or_404(node_id: str) -> Any:
    node = tools.node_registry.get_node(node_id)
    if node is not None and node.is_control_plane:
        raise HTTPException(
            status_code=400,
            detail="the control node runs its own agent; there is nothing to install",
        )
    return _reachable_or_404(node_id)


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _web_url(request: Request, host: str, names: list[str]) -> str:
    """Where a node fetches the agent binary and bundle.

    When the name the operator reached this control plane by is one the
    listener certificate covers (so a node can dial it too), that name, scheme
    and port as the request carried them: a proxy or a non-default port lands
    in the command. Forwarding headers count only where the server is run to
    trust them (it rewrites the request's scheme and host itself). Any other
    name is the browser's own (``localhost``, a DNS alias nodes cannot see),
    so the control address and the configured port stand in.
    """
    reached = (request.url.hostname or "").lower()
    if reached and reached in {n.lower() for n in names}:
        scheme = request.url.scheme
        if scheme in ("http", "https"):
            default = 443 if scheme == "https" else 80
            return f"{scheme}://{agent_join.host_port(reached, request.url.port or default)}"
    return f"http://{agent_join.host_port(host, config.webui_port)}"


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
    _refuse_awaiting(node)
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
    report = await asyncio.to_thread(tools.agent_update.update_node, node, True)
    # The helper rides the same bundle: say where it stands, now.
    report["helper_update"] = await asyncio.to_thread(
        tools.agent_update.helper_after_update, node, report, True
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
    _refuse_awaiting(node)
    try:
        return tools.outbound.probe_node(node)
    except Exception as exc:  # noqa: BLE001 — the transport's own words
        text = str(exc)
        if agent_too_old(exc):
            text = "this node's agent is too old to check; update it"
        raise HTTPException(
            status_code=502, detail=text or exc.__class__.__name__
        ) from exc


@router.get("/{node_id}/doctor")
async def diagnose_node(node_id: str, request: Request):
    """Why is this node not working, read-only. Never changes anything.

    Everything the hub already knows is answered with no SSH; the checks that
    need the machine use the control plane's key, which every install leaves
    behind. A node with no SSH user in the registry is diagnosed on the agent
    channel alone — which is exactly the channel that is down when the doctor
    is most wanted, so the report says which checks it could not reach.
    """
    # Taken before the node is looked up: a removal after the lookup drops this
    # generation, so the reading is not written behind the removal.
    gen = _history_generation(node_id)
    node = tools.node_registry.get_node(node_id)
    if node is None:
        _drop_history_generation(node_id, gen)
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    _refuse_awaiting(node)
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
    payload = {**report.to_dict(), "node_id": node.id}
    # The history is kept off the request: a locked database must not stall
    # the dialog, so the write is bounded and a late one finishes by itself.
    # While one write for this node is still pending, the latest reading waits
    # behind it (one slot, so a stuck database cannot pile writes up).
    if node.id in _HISTORY_PENDING:
        _HISTORY_QUEUED[node.id] = (payload, _caller(request), gen)
        return payload
    write = _start_history_write(node.id, payload, _caller(request), gen)
    try:
        await asyncio.wait_for(asyncio.shield(write), HISTORY_WRITE_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("the doctor's history write for %s is still pending", node.id)
    except Exception:  # noqa: BLE001 - the history never fails a read
        logger.debug("the doctor's history write failed", exc_info=True)
    return payload


@router.get("/{node_id}/doctor/history")
def get_node_doctor_history(
    node_id: str,
    limit: int = Query(100, ge=1, le=500, description="Rows to return"),
    before_seq: int | None = Query(
        None,
        ge=1,
        description="Page cursor: only rows with a smaller `seq` come back "
        "(`next_before_seq` of the previous page)",
    ),
) -> dict[str, Any]:
    """What the doctor found and did on a node, kept, newest first.

    ``{node_id, events, total, limit, next_before_seq, max_per_node,
    retention_days}``. A row is ``{seq, event_id, timestamp, kind, trigger, principal, check, status_from,
    status_to, via, action, applied, detail, report}``: ``kind`` is
    ``diagnose`` (a read that found something, or whose statuses changed),
    ``treat``, ``repair`` (one per step, with ``via`` helper, ssh or human and
    whether it ``applied``) or ``transition`` (the sweep). At most
    ``max_per_node`` rows per node and ``retention_days`` days are kept.
    """
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    return tools.doctor_history.history(node.id, limit, before_seq)


@router.post("/{node_id}/doctor")
async def treat_node(
    node_id: str, request: Request, body: dict[str, Any] = Body(default={})
):
    """Diagnose, repair what is safely repairable, and check again.

    Each repair is carried out the way the node allows: through its privileged
    helper, over SSH with sudo, or reported as the line to run on that machine.
    The control node and a node with no SSH user are treated too (helper or
    line, never a login to itself); ``repairs[].via`` says which was used. Only
    ``fixable-here`` findings are acted on; re-enrolment and a dead disk are
    reported, never attempted. A disruptive helper repair runs only while
    sign-in is on. ``force`` is a list of check ids (``["docker-socket"]``)
    whose Docker restart goes ahead over whatever it still runs, after that
    repair came back ``needs-a-decision``; it never forces another repair.
    Node clean-ups named in ``apply`` or ``restore`` ride the helper too, the
    consequential ones (desktop, snapd) only while sign-in is on. A fix of a
    known kernel problem (``kho-off``) is named in ``apply`` (write it) or
    ``restore`` (take it away) the same way; it needs a reboot, which the
    doctor never does, and rides the helper only while sign-in is on.
    ``sudo_password`` is used for this call, only for an SSH step, and kept
    nowhere.
    """
    # The body is read first: a malformed request is a 400 that never
    # reaches the node or its history.
    sudo_password = str(body.get("sudo_password") or "") or None
    apply = _tuning_ids(body, "apply", extra=(HELPER_INSTALL, *known_issues.FIXES))
    install_helper = HELPER_INSTALL in apply
    # A fix of a known kernel problem (kho-off) is named the same way a
    # clean-up is, and carried out as the decision it is (#267).
    fixes = [i for i in apply if i in known_issues.FIXES]
    apply = [i for i in apply if i != HELPER_INSTALL and i not in known_issues.FIXES]
    restore = _tuning_ids(body, "restore", extra=known_issues.FIXES)
    unfixes = [i for i in restore if i in known_issues.FIXES]
    restore = [i for i in restore if i not in known_issues.FIXES]
    force = _force_ids(body)
    node = tools.node_registry.get_node(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    _refuse_awaiting(node)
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

    async def sudo(_question: str) -> str | None:
        return sudo_password

    target = runtime.control_node_id if node.is_control_plane else node.id
    progress: dict[str, bool] = {}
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
            force=force,
            fixes=fixes,
            unfixes=unfixes,
            progress=progress,
        )
    except Exception as exc:
        # It may have changed the node before it raised; say so in the history.
        await asyncio.to_thread(
            tools.doctor_history.record_treat_failure,
            node.id,
            str(exc) or exc.__class__.__name__,
            scrub=[sudo_password or ""],
            touched=progress.get("steps_started", True),
            **_caller(request),
        )
        tools.doctor_history.publish(node.id, "treat failed")
        if isinstance(exc, BootstrapError):
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        raise
    payload = {**report.to_dict(), "node_id": node.id}
    await asyncio.to_thread(
        tools.doctor_history.record_treat,
        node.id,
        payload,
        scrub=[sudo_password or ""],
        **_caller(request),
    )
    if payload.get("repairs"):
        tools.doctor_history.publish(node.id, "repaired")
    return payload


def _caller(request: Request) -> dict[str, str]:
    """Who ran a doctor call and how it came, for its history rows.

    The principal is the signed-in operator and is empty with sign-in off;
    ``mcp`` is a call that arrived through the MCP endpoint's in-process request.
    """
    from spark_pulse import mcp_auth

    user = getattr(request.state, "user", None)
    if isinstance(user, dict):
        who = str(
            user.get("email")
            or user.get("preferred_username")
            or user.get("name")
            or user.get("sub")
            or ""
        )
    else:
        who = str(user or "")
    trigger = "mcp" if mcp_auth.is_internal(request.headers) else "manual"
    return {"trigger": trigger, "principal": who if config.auth_enabled else ""}


#: Named in a treat's ``apply``, it asks for the helper's install (#303).
HELPER_INSTALL = "helper"


def _force_ids(body: dict[str, Any]) -> list[str]:
    """The checks whose gated repair the operator decided to force."""
    ids = body.get("force") or []
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise HTTPException(
            status_code=400,
            detail="'force' must be a list of check ids, such as [\"docker-socket\"]",
        )
    return ids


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


def _awaiting_or_error(
    node_id: str, *, repair: bool = False, repair_denied: bool = False
):
    """The runtime and node of one awaiting approval.

    With ``repair`` a half-finished admit also passes: the ledger already
    accepts it but its row still says awaiting (the second step of an earlier
    admit never landed), which the caller finishes. ``repair_denied`` is the
    same for a deny: the ledger already refuses it and its row remains.
    """
    runtime = agent_runtime.current()
    if runtime is None:
        raise HTTPException(
            status_code=503, detail="the agent transport is not running"
        )
    node = tools.node_registry.get_node(node_id)
    entry = runtime.server.ledger.get(node_id)
    if node is None or entry is None:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}")
    half_admitted = (
        repair and entry.state == "accepted" and node.state == "awaiting_approval"
    )
    half_denied = (
        repair_denied and entry.state == "denied" and node.state == "awaiting_approval"
    )
    if entry.state != "awaiting_approval" and not (half_admitted or half_denied):
        raise HTTPException(
            status_code=409,
            detail=f"{node.label} is {entry.state}, not awaiting approval",
        )
    return runtime, node


@router.post("/{node_id}/admit")
def admit_node(node_id: str):
    """Admit a node that joined with a token and is awaiting approval (#282).

    Only the operator can; the agent retries on its normal backoff and
    connects once admitted. Not an MCP tool: it is the human approval the
    token flow exists to require.
    """
    runtime, node = _awaiting_or_error(node_id, repair=True)
    # The row first, then the ledger, and the row back if the ledger refuses:
    # a node the ledger accepts while its row still says awaiting is never left
    # by a failure here (and one left so by a crash is finished by a retry).
    updated = tools.node_registry.update_node(node_id, state="unknown")
    if runtime.server.ledger.get(node_id).state == "awaiting_approval":
        try:
            runtime.server.ledger.admit(node_id)
        except (KeyError, ValueError) as exc:
            tools.node_registry.update_node(node_id, state=node.state)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception:
            tools.node_registry.update_node(node_id, state=node.state)
            raise
    return _node_payload(updated)


@router.post("/{node_id}/deny")
def deny_node(node_id: str):
    """Refuse a node that joined with a token (#282).

    Its identity is marked denied (an agent that keeps dialling is refused)
    and its row leaves the node list; a node wanting back in joins again with
    a new token.
    """
    runtime, _node = _awaiting_or_error(node_id, repair_denied=True)
    # The row first, then the ledger, and the row back if the ledger refuses:
    # a node still listed awaiting after it was denied is never the outcome of
    # one failure (and one left by a crash is finished by retrying).
    removed = tools.node_registry.remove_node(node_id)
    try:
        if runtime.server.ledger.get(node_id).state != "denied":
            runtime.server.ledger.deny(node_id, "denied by an operator")
    except Exception as exc:
        tools.node_registry.register_joined(
            node_id=removed.id,
            name=removed.name,
            address=removed.address,
            state="awaiting_approval",
        )
        if isinstance(exc, (KeyError, ValueError)):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return {"denied": True, "node": {**removed.to_dict(), "state": "denied"}}


@router.delete("/{node_id}")
def remove_node(node_id: str):
    """Forget a node.

    This is *forget*: it drops what we know about a machine, and it ends the
    node's identity with it. Its ledger entry goes, so its certificate no longer
    opens a session or renews, and a live session is closed. The agent on the
    machine is not uninstalled; that is a separate action.
    """
    try:
        node = tools.node_registry.remove_node(node_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"No such node: {node_id}") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Its identity goes too, whatever its state: left in the ledger, the node's
    # certificate would still open a session and renew, and a rerun of the join
    # would find an identity for a node nobody knows and keep it.
    runtime = agent_runtime.current()
    if runtime is not None:
        try:
            runtime.server.ledger.remove(node_id)
        except Exception:
            # Put the exact record back: forgotten here and still known there
            # is the inconsistent half. If even that fails, say so and let the
            # operator see the original error; a retry of the delete finishes.
            try:
                tools.node_registry.restore_node(node)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "could not put node %s back after its identity was kept", node_id
                )
            raise

        def end_session() -> None:
            live = runtime.server.hub.get(node_id)
            if live is not None:
                live.abandon(UnreachableReason.DISCONNECTED, "the node was removed")

        # The hub's connections belong to the agent runtime's event loop; this
        # handler runs in a worker thread.
        try:
            runtime.loop.call_soon_threadsafe(end_session)
        except RuntimeError:
            # The loop is closed (shutdown): the session is gone with it, and
            # the delete itself has already happened.
            logger.warning("could not close the session of removed node %s", node_id)
    tools.agent_update.forget_node(node_id)
    _forget_history_writes(node_id)
    try:
        # Its timeline and cursor go with it: a node enrolled again later is
        # a new machine, not a continuation of this one's history.
        tools.node_events.forget(node_id)
        tools.node_health.forget(node_id)
        tools.doctor_history.forget(node_id)
        tools.host_signals.get_sampler().history.forget(node_id)
        tools.usage_history.get_sampler().history.forget(node_id)
    except Exception:  # noqa: BLE001 — forgetting history must not undo the removal
        logger.exception("could not forget the events of node %s", node_id)
    return {"removed": True, "node": _node_payload(node)}
