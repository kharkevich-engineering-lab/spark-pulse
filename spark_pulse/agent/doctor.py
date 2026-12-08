"""Why is this node not working, and can it be fixed from here.

The doctor and the installer share their probes deliberately: everything the
installer measures to *choose* an install, the doctor measures to *explain*
one, and both call :func:`spark_pulse.agent.bootstrap_probe.probe_node`. There
is one probe layer and two callers, so a capability that is measured correctly
for an install is measured correctly for a diagnosis by construction.

**Two channels, and which one is used is itself a finding.** When the agent is
connected, the hub already knows its liveness, its version, its certificate
window and what its Docker daemon answered — no SSH, no login, nothing to
authenticate. When it is *not* connected, which is precisely when the doctor is
called, that channel is gone and SSH is the recovery path. This is the honest
reason the SSH transport survives past bootstrap: it is not an installer, it is
the way in when the thing it installed is down.

**Three outcomes, not two.** Every finding says which of these it is, because
collapsing the third into the second sends someone round in circles:

``fixable-here``
    The doctor can do it: restart a unit, re-enable lingering, fix a mode.
``needs-a-decision``
    Fixable, but not by a program. Re-enrolment destroys a node's identity, so
    it is never something the doctor does because something seemed stuck.
``needs-a-human-on-that-machine``
    A dead disk, a Docker daemon that will not start, a clock that is wrong.
    Real, common, and not reachable from here.

**Safe when nothing is wrong.** :func:`diagnose` runs read-only commands only.
:func:`treat` is the one that changes anything, it changes only what a finding
named, and it re-verifies afterwards. Both are idempotent, and running the
doctor against a healthy node makes no mutation at all — which is asserted in
the tests rather than promised here.

**The control node is not a special case.** It runs an ordinary agent enrolled
in the ordinary way, so it is diagnosed by this function with its own node id
like any peer, and the agent-channel checks work on it with no SSH at all.
That includes ``engine-cache-ownership``, which runs its ``find`` as a
``RunHostProbe`` when there is no SSH session — unprivileged, which is why the
control node's verdict is always ``needs-a-human-on-that-machine`` with the
``chown`` line to run there, while a peer with a sudo path gets the repair.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Sequence

from spark_pulse import tools
from spark_pulse.agent import bundle, doctor_repairs, helper_pb2, node_tuning
from spark_pulse.agent.bootstrap import (
    InstallPaths,
    NodeAccess,
    detect_installation,
    open_node_session,
    paths_for,
)
from spark_pulse.agent.bootstrap_probe import (
    NodeCapabilities,
    PrivilegedRunner,
    SudoDeclined,
    probe_node,
)
from spark_pulse.agent.bootstrap_transport import (
    BootstrapError,
    Connector,
    NodeSession,
    Prompt,
)
from spark_pulse.agent.doctor_checks import (
    BUILDKIT_INVALID_DATABASE_REMEDY,
    CHECKS,
    FIXABLE,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    SSH_ONLY,
    HELPER_CHECK_IDS,
    SSH_READABLE,
    CheckContext,
    Finding,
    Outcome,
    evaluate_helper,
    served_capabilities,
    helper_cannot_install,
    unknown_helper_findings,
)
from spark_pulse.agent.doctor_checks.node import expected_sudoers_commands
from spark_pulse.agent.hub import Liveness
from spark_pulse.agent.local import CONTROL_NODE_NAME
from spark_pulse.agent.operations import NodeOperations
from spark_pulse.agent.server import ControlPlaneServer
from spark_pulse.version import __version__

logger = logging.getLogger(__name__)

__all__ = [
    "DoctorReport",
    "Finding",
    "Repair",
    "REACHABILITY_PROBE",
    "BUILDKIT_INVALID_DATABASE_REMEDY",
    "ENGINE_CACHE_CHECK",
    "diagnose",
    "treat",
]

#: A certificate inside this window is reported before it becomes an outage.
CERT_WARNING_SECONDS = 7 * 24 * 3600

#: Asked of the node's own python, so the answer is the node's view of the
#: control plane rather than ours of the node.
REACHABILITY_PROBE = (
    "python3 -c 'import socket,sys; "
    "socket.create_connection((sys.argv[1], int(sys.argv[2])), 3).close()'"
)

#: Buildkit's own BoltDB, left corrupt by an unclean shutdown, refuses to
#: initialize and takes the whole daemon down with it — seen on a real node
#: as ``error initializing buildkit: error creating buildkit instance: invalid
#: database``. Recognised from the journal because ``docker version`` only
#: ever says the socket is unreachable, never why.
_BUILDKIT_INVALID_DATABASE = re.compile(
    r"initializing buildkit.{0,200}invalid database", re.IGNORECASE | re.DOTALL
)

#: The engine caches on a node, and who owns what is in them.
#:
#: Engines ran as root until 1.28.2 and run as the operator now, so every
#: install that deployed before the upgrade has root-owned files under the
#: caches the engine binds — ``~/.cache/vllm``, ``~/.cache/flashinfer``,
#: ``~/.triton``, ``~/.tilelang``, and the strays HF leaves in
#: ``~/.cache/huggingface``. The first non-root deploy afterwards dies with
#: ``PermissionError: [Errno 13]`` deep inside one of them and nothing in the
#: product names the cause. This check is that name.
ENGINE_CACHE_CHECK = "engine-cache-ownership"

#: The helper's per-unit findings (#303); one install repairs both.
HELPER_IDS = tuple(HELPER_CHECK_IDS.values())

#: After an install the helper is read again this many times, this far apart,
#: before the finding is judged: a unit that was just started takes a moment.
HELPER_RECHECKS = 4
HELPER_RECHECK_SECONDS = 2.0
_sleep = asyncio.sleep

#: How far the count is allowed to walk. A cache with 17,980 foreign entries
#: is as broken as one with 20,000 and the operator does not read the
#: difference, so ``find`` is stopped at this many — ``head`` closing the pipe
#: ends the walk rather than carrying a megabyte of paths back over the wire.
FOREIGN_ENTRY_CAP = 10000

#: Seconds a cache-ownership probe may run. A cold walk of a large cache is
#: seconds, not minutes, and the agent kills anything past its timeout.
CACHE_PROBE_TIMEOUT = 60

#: docker.service and its journal are read with the plain system `systemctl`/
#: `journalctl` regardless of the agent's own scope: the daemon these ask
#: about is always a system service, never the user-scoped unit `paths`
#: describes for the agent itself.
_DOCKER_UNIT = "docker"


@dataclass(frozen=True)
class Repair:
    """Something the doctor did, or declined to do, and why."""

    check: str
    action: str
    applied: bool
    detail: str
    #: How it was carried out (or would have been): ``helper``, ``ssh`` or
    #: ``human``. Empty for a step that is none of those (a re-check).
    via: str = ""


@dataclass
class DoctorReport:
    """What is wrong with one node, and what was done about it."""

    node_id: str
    host: str = ""
    channels: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    repairs: list[Repair] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    #: The container runtime the run backend found: ``docker``, ``podman``,
    #: ``unknown``, or empty when the agent could not be asked.
    runtime: str = ""
    #: For each actionable finding, how a treat would carry it out, before
    #: anything is clicked (:func:`spark_pulse.agent.doctor_repairs.plan_entry`).
    repairs_plan: list[dict[str, Any]] = field(default_factory=list)

    def add(self, finding: Finding) -> Finding:
        self.findings.append(finding)
        return finding

    def get(self, check: str) -> Finding | None:
        for finding in self.findings:
            if finding.check == check:
                return finding
        return None

    @property
    def healthy(self) -> bool:
        """No fault. A node clean-up that is not applied is memory to win back,
        not a fault, so it is left out of this and of :attr:`problems`."""
        return not self.problems and all(
            f.status in ("ok", "unknown") for f in self.findings if f.tuning is None
        )

    @property
    def problems(self) -> list[Finding]:
        return [
            f
            for f in self.findings
            if f.status in ("warn", "broken") and f.tuning is None
        ]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["healthy"] = self.healthy
        return data


# ── Diagnosis ───────────────────────────────────────────────────────────────


async def diagnose(
    server: ControlPlaneServer,
    node_id: str,
    *,
    access: NodeAccess | None = None,
    connector: Connector | None = None,
    tunings: Sequence[str] = (),
    auth_enabled: bool = False,
) -> DoctorReport:
    """Look at a node and say what is wrong. Changes nothing.

    Every finding's verdict is made true to what a treat could do *here*
    (:func:`spark_pulse.agent.doctor_repairs.settle`), and the report carries
    ``repairs_plan``: the transport each actionable finding would use.
    ``auth_enabled`` is whether sign-in is on, which decides whether a
    disruptive repair may ride the helper.

    ``tunings`` names the node clean-ups to look at (the operator's selection
    in Settings, :mod:`spark_pulse.agent.node_tuning`); none by default, so a
    node's report holds nothing it did not ask for.

    ``access`` is optional: without it only the checks the control plane and
    the agent channel can answer are run, and the host-level ones are recorded
    as ``unknown`` rather than guessed. That is the shape of the control node's
    own case too — it needs no SSH at all.
    """
    # The first reading of the agent's own drop-in texts runs the binary: not on
    # the event loop.
    await asyncio.to_thread(expected_sudoers_commands)
    report, _ = await _diagnose(
        server,
        node_id,
        access=access,
        connector=connector,
        tunings=tunings,
        auth_enabled=auth_enabled,
    )
    return report


async def _diagnose(
    server: ControlPlaneServer,
    node_id: str,
    *,
    access: NodeAccess | None,
    connector: Connector | None,
    tunings: Sequence[str],
    auth_enabled: bool,
) -> tuple[DoctorReport, doctor_repairs.RepairEnv]:
    """:func:`diagnose`, and the transports it settled the verdicts against."""
    inventory: dict[str, Any] = {}
    report = await _diagnose_core(
        server,
        node_id,
        access=access,
        connector=connector,
        tunings=tunings,
        inventory=inventory,
    )
    entry = server.ledger.get(node_id)
    env = _repair_env(
        inventory,
        auth_enabled=auth_enabled,
        control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
    )
    # The plan is read from the findings as the checks left them, then the
    # verdicts are made true to it: a row answers a finding by what the check
    # found, and settling one may change what it found.
    report.repairs_plan = [
        plan
        for f in report.findings
        if f.check not in HELPER_IDS
        if (plan := doctor_repairs.plan_entry(f, env)) is not None
    ]
    report.findings = [doctor_repairs.settle(f, env) for f in report.findings]
    return report, env


def _repair_env(
    inventory: dict[str, Any], *, auth_enabled: bool, control_node: bool
) -> doctor_repairs.RepairEnv:
    """Which transports exist on this node, from what the diagnosis read."""
    helper = inventory.get("helper")
    # Every unit that answers: the repairs are hosted by two of them (the
    # engine-cache repair has its own), and a row is offered by its own.
    answering = [
        unit
        for name in (doctor_repairs.ACTIONS_UNIT, doctor_repairs.CACHES_UNIT)
        if helper is not None
        and (unit := helper.unit(name)) is not None
        and unit.state == "RUNNING"
    ]
    running = bool(answering)
    caps = inventory.get("caps")
    return doctor_repairs.RepairEnv(
        helper_running=running,
        helper_units_running=frozenset(u.unit for u in answering),
        helper_capabilities=frozenset(c for u in answering for c in u.capabilities),
        helper_unavailable=frozenset(c for u in answering for c, _ in u.unavailable),
        auth_enabled=auth_enabled,
        ssh=caps is not None,
        sudo=caps is not None and _has_sudo_path(caps),
        passwordless=caps is not None
        and bool(caps.sudo.is_root or caps.sudo.passwordless_all),
        control_node=control_node,
        manager_restart=caps is not None
        and inventory.get("scope") == "user"
        and caps.uid > 0,
    )


async def _diagnose_core(
    server: ControlPlaneServer,
    node_id: str,
    *,
    access: NodeAccess | None,
    connector: Connector | None,
    tunings: Sequence[str],
    inventory: dict[str, Any],
) -> DoctorReport:
    """The reads. ``inventory`` is filled with what a repair needs to choose a
    transport: the helper's reading and the SSH probe, when there was one."""
    report = DoctorReport(node_id=node_id, host=access.host if access else "")
    unanswered: dict[str, Finding] = {}
    entry = server.ledger.get(node_id)
    connected = server.hub.is_connected(node_id)

    if entry is None:
        report.add(
            Finding(
                "membership",
                "broken",
                f"{node_id} is not in this control plane's enrollment ledger",
                verdict=NEEDS_DECISION,
                remedy="enrol the node, or restore the ledger; nothing here can "
                "invent a membership",
            )
        )
    else:
        report.add(
            Finding(
                "membership",
                "ok",
                f"enrolled as {entry.name or node_id} in state {entry.state}",
            )
        )

    _check_connection(server, node_id, connected, report)
    if connected:
        report.channels.append("agent")
        _check_agent_facts(server, node_id, report)
        lost: list[str] = []
        probe = _agent_probe(server, node_id, lost)
        await _check_runtime(server, node_id, entry, report, lost)
        connection = server.hub.get(node_id)
        fabric, fabric_error = await _fabric_record(node_id, entry)
        facts = connection.facts if connection is not None else None
        # The helper is read first: what it serves is an input to the privilege
        # check, which stops calling a drop-in it covers a gap.
        inventory["helper"] = await _check_helper(
            server,
            node_id,
            entry,
            report,
            facts=facts,
            ssh=access is not None,
        )
        unanswered = await _check_catalogue(
            entry,
            report,
            probe,
            facts=facts,
            fabric=fabric,
            skip_fabric=bool(fabric_error),
            helper_capabilities=_helper_capabilities(inventory["helper"], facts),
        )
    else:
        # Not connected: nothing but the agent can read these, SSH included.
        fabric, fabric_error = await _fabric_record(node_id, entry)
        unanswered = _agent_did_not_answer(
            entry, fabric, skip_fabric=bool(fabric_error)
        )
    if fabric_error:
        unanswered.update(_fabric_unreadable(fabric_error))
    _check_certificate(entry, report)

    if access is None:
        await _check_engine_caches_over_agent(server, node_id, connected, report)
        await _check_tunings_over_agent(server, node_id, connected, tunings, report)
        for finding in unanswered.values():
            report.add(finding)
        for check in _ssh_checks(report):
            report.add(
                Finding(
                    check,
                    "unknown",
                    "no SSH access was offered, so this was not looked at",
                    channel="ssh",
                )
            )
        return report

    try:
        session = await open_node_session(server, access, connector=connector)
    except (BootstrapError, OSError, asyncio.TimeoutError) as exc:
        # SSH is the recovery channel, and it is down too. That is a finding,
        # not a crash: the agent-channel checks above still stand, and the
        # host-level ones say plainly they could not be reached.
        reason = f"could not reach {access.host} over SSH: {str(exc)[:160]}"
        logger.info("doctor: %s", reason)
        await _check_engine_caches_over_agent(server, node_id, connected, report)
        await _check_tunings_over_agent(server, node_id, connected, tunings, report)
        for finding in unanswered.values():
            report.add(finding)
        for check in _ssh_checks(report):
            report.add(Finding(check, "unknown", reason, channel="ssh"))
        _gate_helper(report, f"the helper cannot be installed from here: {reason}")
        return report

    report.channels.append("ssh")
    try:
        caps = await probe_node(session, username=access.username)
        inventory["caps"] = caps
        report.capabilities = caps.to_dict()
        paths = await detect_installation(session, caps) or paths_for("user", caps)
        inventory["scope"] = paths.scope
        if caps.uid == 0 or paths.scope == "system":
            _gate_helper(
                report,
                "the agent runs as root (a system unit), and the helper would "
                "answer exactly one agent uid: nothing to install here",
            )
        elif not _has_sudo_path(caps):
            _gate_helper(
                report,
                f"{caps.user} has no sudo path to root on this node, which the "
                "helper install needs",
            )
        # What the agent did not answer is read over SSH; with no agent at
        # all that is every catalogued check.
        fallback = (
            frozenset(unanswered)
            if connected
            else frozenset(c.id for c in CHECKS if "ssh" not in c.needs)
        ) & SSH_READABLE
        await _check_host(server, session, caps, paths, report, fallback=fallback)
        # What only the agent can read stays unknown over SSH: nothing here
        # logs in to read a fabric counter.
        for check_id, finding in unanswered.items():
            if check_id not in SSH_READABLE:
                report.add(finding)
        await _check_tunings(
            _ssh_probe(session),
            tunings,
            report,
            channel="ssh",
            repairable=_has_sudo_path(caps),
        )
    finally:
        await session.close()
    return report


def _ssh_checks(report: DoctorReport) -> tuple[str, ...]:
    """The checks only SSH can answer.

    With the agent connected the catalogue read the rest through it
    (:func:`_check_catalogue`), so only the identity files and the node's own
    view of the control plane need a login. Without it, all of them do.
    """
    if "agent" in report.channels:
        return SSH_ONLY
    checks = (
        "unit",
        "linger",
        "docker-socket",
        "identity",
        "reachability",
        "disk",
        "clock",
    )
    return checks


def _agent_probe(
    server: ControlPlaneServer, node_id: str, lost: list[str] | None = None
) -> Any:
    """``RunHostProbe`` as an :class:`Outcome`-returning callable.

    The hub waits five seconds longer than the agent is told to (as
    :func:`_check_runtime` does), so a command that overruns comes back as the
    agent's own exit 124 rather than as a hub timeout. A command that never
    answered, or ran out of time, is ``unreachable`` for *its* check only; the
    asking stops for the whole node once the hub itself gets no answer.
    """
    from spark_pulse.agent.operations import NodeOperations

    ops = NodeOperations(server.hub, node_id, timeout=RUNTIME_PROBE_TIMEOUT + 5)
    lost = lost if lost is not None else []

    async def run(command: str) -> Outcome:
        if lost:
            return Outcome(reachable=False, error=lost[0])
        try:
            result = await ops.run_host_probe(
                command, timeout_seconds=RUNTIME_PROBE_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            reason = (
                "the node's agent could not run the check: "
                f"{str(exc)[:160] or type(exc).__name__}"
            )
            # The hub gave no answer (the agent holds the stream and is
            # silent, is too old for the op, or is gone): the rest of the
            # node's checks are unknown at once rather than one timeout each.
            # An agent that *answered* a timeout (exit 124) below is only
            # slow on that command.
            lost.append(reason)
            return Outcome(reachable=False, error=reason)
        code = int(getattr(result, "exit_code", 1))
        stderr = str(getattr(result, "stderr", "") or "")
        if code == 124 and "timed out" in stderr:
            return Outcome(
                reachable=False,
                error=f"the node's agent could not run the check: {stderr.strip()}",
            )
        return Outcome(
            reachable=True,
            returncode=code,
            stdout=str(getattr(result, "stdout", "") or ""),
            stderr=stderr,
        )

    return run


def fabric_record_for(node_id: str, *, control_node: bool = False) -> Any:
    """The registry's fabric record for a node and the peers it shares a /24
    with, or ``None`` when the node is not in the registry. A peer marked dead
    is not asked."""
    from ipaddress import IPv4Interface

    from spark_pulse import tools
    from spark_pulse.agent.doctor_checks import FabricRecord

    # An inert control row (control-only) has no agent to be a fabric peer.
    nodes = tools.node_registry.admitted_nodes()
    registry_id = node_id
    if control_node:
        me = tools.node_registry.self_node()
        registry_id = me.id if me else node_id
    mine = next((n for n in nodes if n.id == registry_id), None)
    if mine is None:
        return None

    def net(address: str) -> Any:
        try:
            return IPv4Interface(f"{address}/24").network
        except ValueError:
            return None

    def bare(addresses: Any) -> tuple[str, ...]:
        return tuple(a.partition("/")[0] for a in addresses)

    addresses = bare(mine.fabric_addresses)
    ours = {net(a) for a in addresses} - {None}
    peers = tuple(
        a
        for n in nodes
        if n.id != mine.id and n.state != "dead"
        for a in bare(n.fabric_addresses)
        if net(a) in ours
    )
    return FabricRecord(
        mine.ethernet_interface, tuple(mine.infiniband_interfaces), addresses, peers
    )


async def _fabric_record(node_id: str, entry: Any) -> tuple[Any, str]:
    """``(record, error)``: the registry's fabric record, read off the event
    loop (it is a database read). A failure is logged and returned as text:
    the fabric checks then say ``unknown`` with it, rather than vanishing or
    ending the whole diagnosis."""
    try:
        record = await asyncio.to_thread(
            fabric_record_for,
            node_id,
            control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
        )
        return record, ""
    except Exception as exc:  # noqa: BLE001 - a registry fault must not end the doctor
        logger.warning(
            "doctor: could not read the fabric record of %s", node_id, exc_info=True
        )
        return None, str(exc)[:160] or type(exc).__name__


def _fabric_unreadable(error: str) -> dict[str, Finding]:
    """Every fabric check as ``unknown`` because the registry could not be read."""
    return {
        c.id: Finding(
            c.id,
            "unknown",
            f"could not read the fabric record: {error}",
            category=c.category,
            tier=c.tier,
        )
        for c in CHECKS
        if c.category == "fabric"
    }


def _agent_did_not_answer(
    entry: Any, fabric: Any, *, skip_fabric: bool = False
) -> dict[str, Finding]:
    """Every applicable agent-only check as ``unknown``, for a node whose agent
    is not connected: nothing else can read it, SSH included."""

    ctx = CheckContext(
        control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME, fabric=fabric
    )
    found = {
        c.id: Finding(
            c.id,
            "unknown",
            "the agent did not answer",
            channel="agent",
            category=c.category,
            tier=c.tier,
        )
        for c in CHECKS
        if c.agent_only
        and c.applies(ctx)
        and not (skip_fabric and c.category == "fabric")
    }
    for finding in unknown_helper_findings("the agent did not answer"):
        found[finding.check] = finding
    return found


async def _check_catalogue(
    entry: Any,
    report: DoctorReport,
    run: Any,
    *,
    facts: Any = None,
    fabric: Any = None,
    skip_fabric: bool = False,
    helper_capabilities: frozenset[str] = frozenset(),
) -> dict[str, Finding]:
    """Every catalogued check that needs only the agent, read through it.

    Answered checks go on the report. A check whose probe never ran (an agent
    too old for the op, a dropped call, a timeout) is *not* added: it is
    returned, as the ``unknown`` it would be, so the caller can read it over
    SSH when a session is open and say ``unknown`` only when that is not so.
    """
    from spark_pulse.agent.doctor_checks import evaluate_outputs

    base = CheckContext(
        runtime=report.runtime,
        control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
        facts=facts,
        fabric=fabric,
        helper_capabilities=helper_capabilities,
    )
    unanswered: dict[str, Finding] = {}
    #: A probe several checks share is run once.
    asked: dict[str, Outcome] = {}

    async def ask(command: str) -> Outcome:
        if command not in asked:
            asked[command] = await run(command)
        return asked[command]

    for check in CHECKS:
        if "ssh" in check.needs or not check.applies(base):
            continue
        if skip_fabric and check.category == "fabric":
            continue  # reported unknown by the caller: no record to judge by
        outputs = (
            []
            if check.privilege == "helper-read"
            else [await ask(c) for c in check.commands_for(base)]
        )
        # The clock is read against the moment its own command came back, not
        # a moment before the first check began.
        ctx = replace(base, now=time.time())
        finding = evaluate_outputs(check, outputs, ctx, channel="agent")
        if finding is None:
            continue
        if any(not o.reachable for o in outputs):
            unanswered[check.id] = finding
        else:
            report.add(finding)
    return unanswered


def _gate_helper(report: DoctorReport, reason: str) -> None:
    """Withdraw the helper install where it cannot run: those findings are for
    a person, with the reason."""
    report.findings = [
        helper_cannot_install(f, reason) if f.install else f for f in report.findings
    ]


async def _check_helper(
    server: ControlPlaneServer,
    node_id: str,
    entry: Any,
    report: DoctorReport,
    *,
    facts: Any,
    ssh: bool,
) -> Any:
    """The privileged helper, one finding per unit (#303), read through the
    node's own agent. An agent too old to be asked, or one that could not be,
    is ``unknown`` with the reason, never ``absent``. Returns the reading
    (``None`` when it could not be made at all), which a repair chooses its
    transport from."""
    helper = None
    try:
        ops = NodeOperations(server.hub, node_id, timeout=RUNTIME_PROBE_TIMEOUT)
        try:
            helper = tools.helper.report_of(await ops.get_helper_status())
        except Exception as exc:  # noqa: BLE001 - unreadable() decides what is a bug
            helper = tools.helper.unreadable(exc)
        platform = str(getattr(facts, "platform", "") or "")
        # Nothing packaged (a source checkout) is nothing to be out of date from.
        current, shipped = helper_standing(platform)
        found = evaluate_helper(
            helper.units,
            control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
            ssh=ssh,
            reason=helper.reason,
            current=current,
            shipped_version=shipped,
            installable=_helper_installable(platform),
        )
    except Exception as exc:  # noqa: BLE001 - a bug here must not end the doctor
        logger.exception("doctor: reading the helper failed for %s", node_id)
        found = unknown_helper_findings(
            f"the helper could not be read: {str(exc)[:160] or type(exc).__name__}"
        )
    for finding in found:
        report.add(finding)
    return helper


def _helper_capabilities(helper: Any, facts: Any) -> frozenset[str]:
    """What the node's running, current helper serves (empty when it could not
    be read)."""
    units = getattr(helper, "units", None)
    if not units:
        return frozenset()
    current, shipped = helper_standing(str(getattr(facts, "platform", "") or ""))
    return served_capabilities(units, current, shipped)


def helper_standing(platform: str) -> tuple[Any, str]:
    """``(current, shipped_version)`` to judge a running helper against: the
    check ``current(unit)`` is whether it is the packaged digest for
    ``platform``, or ``None`` when no helper is packaged (a source checkout), so
    nothing is judged out of date."""
    if not bundle.helper_digests():
        return None, ""
    # No build for this node's platform, or a platform nobody reported, is
    # nothing to compare against: not out of date, and no install to offer.
    version = _shipped_helper_version(platform)
    if not version:
        return None, ""
    return (
        lambda unit: bundle.is_helper_current(unit.binary_sha256, platform),
        version,
    )


def _shipped_helper_path(platform: str) -> Any:
    """The helper build this control plane ships for ``platform``, or ``None``:
    no build for that platform, or the platform is not known (this machine's
    architecture says nothing about a peer's)."""
    target = bundle.target_for_platform(platform) if platform else ""
    return bundle.helper_binary(target) if target else None


def _helper_installable(platform: str) -> bool:
    """Whether an install is possible. A platform that is not reported is not
    known to lack a build, so the install itself decides."""
    return True if not platform else _shipped_helper_path(platform) is not None


def _shipped_helper_version(platform: str) -> str:
    path = _shipped_helper_path(platform)
    return bundle.helper_version_of(path) if path is not None else ""


def _check_connection(
    server: ControlPlaneServer, node_id: str, connected: bool, report: DoctorReport
) -> None:
    if not connected:
        report.add(
            Finding(
                "agent-connection",
                "broken",
                "the agent is not connected to the control plane",
                channel="control-plane",
                verdict=FIXABLE,
                remedy="start the agent's unit on the node",
            )
        )
        return
    liveness = server.hub.liveness(node_id)
    if liveness is Liveness.HEALTHY:
        report.add(
            Finding("agent-connection", "ok", "connected and heartbeating", "agent")
        )
    else:
        report.add(
            Finding(
                "agent-connection",
                "warn" if liveness is Liveness.UNKNOWN else "broken",
                f"the stream is open but the agent is {liveness.value}: no recent "
                "heartbeat",
                channel="agent",
                verdict=FIXABLE,
                remedy="restart the agent's unit",
            )
        )


def _check_agent_facts(
    server: ControlPlaneServer, node_id: str, report: DoctorReport
) -> None:
    """Everything the hub already knows. No SSH, no login, no cost."""
    connection = server.hub.get(node_id)
    if connection is None:  # pragma: no cover - raced with a disconnect
        return
    snapshot = connection.snapshot()

    digest = str(getattr(snapshot.facts, "binary_sha256", "") or "")
    if digest:
        from spark_pulse.agent.bundle import packaged_digests

        stale = digest not in packaged_digests().values()
    else:
        stale = bool(snapshot.agent_version) and snapshot.agent_version != __version__
    if stale:
        report.add(
            Finding(
                "agent-version",
                "warn",
                f"the node runs agent {snapshot.agent_version}; this control "
                f"plane is {__version__}",
                channel="agent",
                verdict=FIXABLE,
                remedy="reinstall the agent to ship the current bundle; the node "
                "keeps its identity and rejoins as the same node",
            )
        )
    else:
        report.add(
            Finding(
                "agent-version",
                "ok",
                f"agent {snapshot.agent_version or __version__}",
                "agent",
            )
        )


#: How long one runtime command may take on the node. They are each a single
#: ``podman info`` / ``docker info`` / ``systemctl --user`` call.
RUNTIME_PROBE_TIMEOUT = 15


async def _check_runtime(
    server: ControlPlaneServer,
    node_id: str,
    entry: Any,
    report: DoctorReport,
    lost: list[str] | None = None,
) -> None:
    """The node's container runtime, as the run backend checks it (#168, #365).

    Which checks apply — Docker's daemon and toolkit, Podman's CDI GPU,
    socket and subordinate ids, or "no daemon answered" with the socket that
    does exist — is the agent's decision, from the runtime it reached: it reads
    the daemon, the CDI directories and the subuid files itself and answers
    ``CheckNode`` with typed findings, which the backend words. Nothing is sent
    as shell. The control node is covered over its own agent, so there is no
    SSH at all. ``lost`` is the guard :func:`_agent_probe` keeps: the first
    time the hub gets no answer from the agent it is written to, and nothing
    else is asked of that node, so a silent agent costs one timeout.
    """
    from spark_pulse.agent import checks as node_checks
    from spark_pulse.tools import backends

    loop = asyncio.get_running_loop()
    ops = NodeOperations(
        server.hub, node_id, timeout=node_checks.RUNTIME_CHECK_HUB_TIMEOUT
    )

    lost = lost if lost is not None else []

    def check(request: node_checks.CheckRequest) -> node_checks.NodeChecks:
        # The backend's check is synchronous and runs on a worker thread.
        async def ask() -> node_checks.NodeChecks:
            if lost:
                raise node_checks.NodeChecksUnavailable(lost[0])
            try:
                return node_checks.NodeChecks.from_pb(
                    await ops.check_node(request.to_pb())
                )
            except Exception as exc:  # noqa: BLE001 — every transport failure alike
                reason = (
                    getattr(exc, "error_message", "")
                    or str(exc)[:160]
                    or type(exc).__name__
                )
                outdated = "carries no op" in reason
                if not outdated:
                    # No answer from the hub: the rest of the node's checks
                    # are unknown at once rather than one timeout each.
                    lost.append(f"the node's agent could not run the check: {reason}")
                raise node_checks.NodeChecksUnavailable(
                    reason, outdated=outdated
                ) from exc

        future = asyncio.run_coroutine_threadsafe(ask(), loop)
        # Above the hub's own wait, so the hub answers before this gives up.
        return future.result(timeout=node_checks.RUNTIME_CHECK_HUB_TIMEOUT + 5)

    label = (getattr(entry, "name", "") or node_id) if entry is not None else node_id
    found = await asyncio.to_thread(
        backends.backend_for().diagnose, node_id, label, check
    )
    report.runtime = found.runtime
    for finding in found.findings:
        report.add(
            Finding(
                finding.check,
                finding.status,
                finding.detail,
                channel="agent",
                verdict=(
                    NEEDS_HUMAN
                    if finding.status in ("broken", "warn")
                    else NOTHING_TO_DO
                ),
                remedy=finding.remedy,
            )
        )


def _check_certificate(entry: Any, report: DoctorReport) -> None:
    if entry is None or not entry.cert_not_after:
        report.add(
            Finding(
                "certificate",
                "unknown",
                "no certificate window is recorded for this node",
            )
        )
        return
    remaining = entry.cert_not_after - time.time()
    if remaining <= 0:
        report.add(
            Finding(
                "certificate",
                "broken",
                f"the node's certificate expired {int(-remaining) // 3600}h ago; "
                "renewal runs over the authenticated channel, so an agent that "
                "was off through its whole renewal window cannot renew itself",
                verdict=NEEDS_DECISION,
                remedy="re-enrol the node (remove_node_and_identity, then "
                "install) — that is destructive and is an operator's call, "
                "never the doctor's",
            )
        )
    elif remaining < CERT_WARNING_SECONDS:
        report.add(
            Finding(
                "certificate",
                "warn",
                f"the certificate expires in {int(remaining) // 3600}h and "
                "renewal has not happened",
                verdict=FIXABLE,
                remedy="restart the agent so its renewal loop runs",
            )
        )
    else:
        report.add(
            Finding(
                "certificate",
                "ok",
                f"valid for another {int(remaining) // 86400}d",
            )
        )


async def _check_host(
    server: ControlPlaneServer,
    session: NodeSession,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: DoctorReport,
    *,
    fallback: frozenset[str] = frozenset(),
) -> None:
    """The checks that need to be on the machine. All read-only.

    The unit, linger, docker socket, disk and clock are read through the
    agent when it answers (the catalogue, see :func:`_check_catalogue`); only
    the ids in ``fallback`` — the ones it did not — are read here, so the
    genuinely SSH-only checks are all that always run.
    """
    if fallback & {"unit", "linger", "docker-socket"}:
        # The same reads the agent would have made, asked over this login;
        # only the findings the agent left unanswered are kept.
        scratch = DoctorReport(node_id=report.node_id, runtime=report.runtime)
        await _check_host_unit_docker(session, caps, paths, scratch)
        for finding in scratch.findings:
            if finding.check in fallback:
                report.add(finding)
    await _check_host_rest(server, session, caps, paths, report, fallback=fallback)


async def _check_host_unit_docker(
    session: NodeSession,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: DoctorReport,
) -> None:
    """The unit, lingering and the Docker socket over SSH: the agent is down."""
    unit = await session.run(
        f"{paths.systemctl} is-active {paths.unit_name}", timeout=20
    )
    enabled = await session.run(
        f"{paths.systemctl} is-enabled {paths.unit_name}", timeout=20
    )
    active = unit.stdout.strip() == "active"
    if active and enabled.ok:
        report.add(
            Finding("unit", "ok", f"{paths.unit_name} is active and enabled", "ssh")
        )
    else:
        report.add(
            Finding(
                "unit",
                "broken",
                f"{paths.unit_name} is {unit.stdout.strip() or 'not installed'} and "
                f"{enabled.stdout.strip() or 'not enabled'}",
                channel="ssh",
                verdict=FIXABLE,
                remedy=f"{paths.systemctl} enable --now {paths.unit_name}",
            )
        )

    if paths.scope == "user":
        if caps.linger:
            report.add(
                Finding("linger", "ok", f"lingering is on for {caps.user}", "ssh")
            )
        else:
            report.add(
                Finding(
                    "linger",
                    "broken" if caps.linger is False else "unknown",
                    f"lingering is off for {caps.user}, so the agent stops when "
                    "they log out and does not start at boot — the fault that "
                    "reads as 'it works until I close my laptop'",
                    channel="ssh",
                    verdict=FIXABLE,
                    remedy=f"loginctl enable-linger {caps.user}",
                )
            )
    else:
        report.add(
            Finding("linger", "ok", "a system unit does not depend on lingering", "ssh")
        )

    if report.runtime == "podman":
        # The docker group and docker.service say nothing about a Podman
        # node; its socket, CDI spec and subordinate ids were checked through
        # the agent (see _check_runtime).
        pass
    elif caps.docker_socket:
        report.add(
            Finding(
                "docker-socket",
                "ok",
                f"reachable as {caps.user} (docker {caps.docker_version})",
                "ssh",
            )
        )
    elif "cannot connect to the docker daemon" in caps.docker_error.lower():
        unit_state, journal_tail, journal_note = await _docker_daemon_journal(session)
        detail = (
            f"the Docker daemon is not answering on this node: "
            f"{caps.docker_error[:160]}; systemctl reports docker.service is "
            f"{unit_state}"
        )
        last_line = next(
            (line for line in reversed(journal_tail.splitlines()) if line.strip()), ""
        )
        if last_line:
            detail += f"; journalctl's last line: {last_line.strip()[:200]}"
        elif journal_note:
            detail += f"; {journal_note}"
        if _BUILDKIT_INVALID_DATABASE.search(journal_tail):
            report.add(
                Finding(
                    "docker-socket",
                    "broken",
                    detail,
                    channel="ssh",
                    verdict=FIXABLE,
                    remedy=BUILDKIT_INVALID_DATABASE_REMEDY,
                )
            )
        else:
            report.add(
                Finding(
                    "docker-socket",
                    "broken",
                    detail,
                    channel="ssh",
                    verdict=NEEDS_HUMAN,
                    remedy="the daemon itself is down; restarting it from here would "
                    "kill whatever it is still running",
                )
            )
    else:
        report.add(
            Finding(
                "docker-socket",
                "broken",
                f"{caps.user} cannot reach the Docker socket: {caps.docker_error[:160]}"
                + (
                    ""
                    if caps.in_docker_group
                    else f"; {caps.user} is not in the docker group"
                ),
                channel="ssh",
                verdict=FIXABLE,
                remedy=f"usermod -aG docker {caps.user}, then restart this user's "
                "systemd manager — a group added now is not in the current login",
            )
        )


async def _check_host_rest(
    server: ControlPlaneServer,
    session: NodeSession,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: DoctorReport,
    *,
    fallback: frozenset[str],
) -> None:
    """Identity, reachability and the caches (and disk and clock when the agent
    is down) — everything after the unit and the Docker socket."""
    await _check_identity(server, session, paths, report)
    await _check_reachability(server, session, paths, report)
    await _check_host_disk_clock(session, paths, report, fallback)

    await _check_engine_caches(
        _ssh_probe(session),
        caps.user,
        report,
        channel="ssh",
        repairable=_has_sudo_path(caps),
    )


async def _check_reachability(
    server: ControlPlaneServer,
    session: NodeSession,
    paths: InstallPaths,
    report: DoctorReport,
) -> None:
    """Whether the node can open the session port, asked of the node itself."""
    target = await _control_target(session, paths)
    host, _, port = target.rpartition(":")
    reach = await session.run(
        f"{REACHABILITY_PROBE} {shlex.quote(host or '127.0.0.1')} "
        f"{shlex.quote(port or str(server.session_port))}",
        timeout=20,
    )
    if reach.ok:
        report.add(
            Finding("reachability", "ok", "the node can reach the session port", "ssh")
        )
    else:
        report.add(
            Finding(
                "reachability",
                "broken",
                f"the node cannot open a connection to {target or 'the control plane'}"
                "; an agent here would redial forever",
                channel="ssh",
                verdict=NEEDS_HUMAN,
                remedy="a route, a firewall, or a fabric link — none of it is "
                "reachable from the control plane",
            )
        )


async def _check_host_disk_clock(
    session: NodeSession,
    paths: InstallPaths,
    report: DoctorReport,
    fallback: frozenset[str],
) -> None:
    """Disk and clock over SSH, for what the agent did not answer. The reading
    is the catalogue's own (``evaluate_disk``/``evaluate_clock``)."""
    from spark_pulse.agent.doctor_checks import check_for, evaluate_outputs

    ctx = CheckContext(now=time.time())
    for check_id, command in (
        ("disk", f"df -Pk {shlex.quote(paths.identity_dir)}"),
        ("clock", "date +%s"),
    ):
        if check_id not in fallback:
            continue
        result = await session.run(command, timeout=20)
        outcome = Outcome(True, result.returncode, result.stdout, result.stderr)
        finding = evaluate_outputs(check_for(check_id), [outcome], ctx, channel="ssh")
        if finding is not None:
            report.add(finding)


async def _check_identity(
    server: ControlPlaneServer,
    session: NodeSession,
    paths: InstallPaths,
    report: DoctorReport,
) -> None:
    """The directory, its modes, and whether its pin still matches ours."""
    import json

    listing = await session.run(
        f"cat {shlex.quote(paths.identity_dir)}/identity.json 2>/dev/null", timeout=20
    )
    if not listing.ok or not listing.stdout.strip():
        report.add(
            Finding(
                "identity",
                "broken",
                f"{paths.identity_dir} holds no readable identity",
                channel="ssh",
                verdict=NEEDS_DECISION,
                remedy="enrol the node; the doctor never mints an identity on its own",
            )
        )
        return
    try:
        identity = json.loads(listing.stdout)
    except json.JSONDecodeError:
        report.add(
            Finding(
                "identity",
                "broken",
                f"{paths.identity_dir}/identity.json is present but unparseable — "
                "half an identity, which is a failed install rather than a node "
                "that has never enrolled",
                channel="ssh",
                verdict=NEEDS_DECISION,
                remedy="a human decides whether to restore it or re-enrol; "
                "guessing here would orphan a uuid",
            )
        )
        return

    mode = await session.run(
        f"stat -c '%a' {shlex.quote(paths.identity_dir)}/node.key", timeout=20
    )
    bits = mode.stdout.strip()
    if bits and bits not in ("600", "400"):
        report.add(
            Finding(
                "identity-permissions",
                "warn",
                f"{paths.identity_dir}/node.key is mode {bits}; the node's private "
                "key is readable by more than its owner",
                channel="ssh",
                verdict=FIXABLE,
                remedy=f"chmod 600 {paths.identity_dir}/node.key",
            )
        )
    else:
        report.add(
            Finding(
                "identity-permissions", "ok", f"node.key is mode {bits or '600'}", "ssh"
            )
        )

    pin = str(identity.get("trust_bundle_pin") or "")
    if pin and pin != server.trust_bundle_pin:
        report.add(
            Finding(
                "trust-bundle",
                "broken",
                "the node pinned a trust bundle this control plane no longer has: "
                "the CA rotated while the node was away, so its certificate can "
                "never be renewed and a fresh bundle would be refused by the pin "
                "that exists to refuse it",
                channel="ssh",
                verdict=NEEDS_DECISION,
                remedy="re-enrol the node — destructive, and an operator's call",
            )
        )
    else:
        report.add(Finding("trust-bundle", "ok", "the pin matches this CA", "ssh"))
        bundle = await session.run(
            f"cat {shlex.quote(paths.identity_dir)}/ca.pem 2>/dev/null", timeout=20
        )
        if bundle.stdout.encode() != server.trust_bundle_pem:
            report.add(
                Finding(
                    "trust-bundle-file",
                    "warn",
                    "the pin matches but the bundle on disk does not — a truncated "
                    "or partly written ca.pem",
                    channel="ssh",
                    verdict=FIXABLE,
                    remedy="re-push the trust bundle; the pin makes that safe",
                )
            )
        else:
            report.add(Finding("trust-bundle-file", "ok", "ca.pem is intact", "ssh"))

    report.add(
        Finding(
            "identity",
            "ok",
            f"node {identity.get('node_id')} at {paths.identity_dir}",
            "ssh",
        )
    )


async def _control_target(session: NodeSession, paths: InstallPaths) -> str:
    """The address the node's own unit says to dial.

    Read from the unit rather than assumed from this process's configuration:
    "can this node reach its control plane" is only meaningful about the
    address the node is actually using.
    """
    unit = await session.run(
        f"cat {shlex.quote(paths.unit_path)} 2>/dev/null", timeout=20
    )
    for line in unit.stdout.splitlines():
        if line.startswith("ExecStart=") and "--control" in line:
            parts = line.split()
            index = parts.index("--control")
            if index + 1 < len(parts):
                return parts[index + 1]
    return ""


async def _docker_daemon_journal(session: NodeSession) -> tuple[str, str, str]:
    """What the daemon itself last said, best effort.

    ``systemctl is-active`` needs no privilege, so it always answers.
    ``journalctl -u docker`` needs membership in ``systemd-journal`` or
    ``adm`` — the DGX OS login user has the latter, but a node is not
    guaranteed to — so a refusal is reported rather than raised: one
    unreadable line does not take down every other finding.

    Returns ``(unit_state, journal_tail, note)``: ``journal_tail`` is the last
    ~20 lines when they could be read, empty otherwise, with ``note``
    explaining why in that case.
    """
    unit = await session.run(f"systemctl is-active {_DOCKER_UNIT}", timeout=20)
    unit_state = (unit.stdout.strip() or unit.stderr.strip() or "unknown").splitlines()[
        0
    ]

    journal = await session.run(
        f"journalctl -u {_DOCKER_UNIT} --no-pager -n 20", timeout=20
    )
    output = (journal.stdout or "").strip()
    if journal.ok and output:
        return unit_state, output, ""

    problem = (journal.stderr or journal.stdout or "").strip()
    if "permission" in problem.lower() or "denied" in problem.lower():
        note = f"could not read the docker journal: {problem[:160]}"
    elif problem:
        note = f"journalctl reported: {problem[:160]}"
    else:
        note = "journalctl -u docker returned nothing"
    return unit_state, "", note


# ── The engine caches, and who owns them ────────────────────────────────────


def _engine_cache_dirs() -> list[str]:
    """The directories a deploy binds into the engine container.

    Read from :func:`spark_pulse.tools.native_runtime.engine_cache_dirs`, never
    restated here: a second list would be the one that goes out of date, and a
    cache the deploy mounts but the doctor never looks at is exactly the gap
    this check exists to close.
    """
    from spark_pulse import tools

    return list(tools.native_runtime.engine_cache_dirs())


def _shell_path(path: str) -> str:
    """One path as an argument, with ``~`` left expandable by the far end.

    ``shlex.quote`` would quote the tilde too, and a quoted tilde is a literal
    directory named ``~``. The home that matters is the one on the node, so
    the path travels as ``"$HOME/..."`` and the node's own shell resolves it.
    """
    if path == "~" or path.startswith("~/"):
        return '"$HOME' + path[1:] + '"'
    return shlex.quote(path)


def _foreign_count_command(directory: str, user: str) -> str:
    """Count entries under ``directory`` that ``user`` does not own, bounded.

    ``-xdev`` keeps the walk off a mounted model share; ``2>/dev/null`` makes a
    directory that is not there a count of zero rather than a finding; and
    ``head`` caps both the walk and the bytes that come back.
    """
    return (
        f"find {_shell_path(directory)} -xdev ! -user {shlex.quote(user)} "
        f"2>/dev/null | head -n {FOREIGN_ENTRY_CAP + 1} | wc -l"
    )


def _entry_count(stdout: str) -> int | None:
    """``wc -l``'s answer, or ``None`` when that is not what came back."""
    for line in stdout.splitlines():
        token = line.strip().split(" ")[0]
        if token.isdigit():
            return int(token)
    return None


async def _foreign_owned(
    run: Any, dirs: list[str], user: str
) -> tuple[list[tuple[str, int]], str]:
    """``(directory, count)`` for each directory holding files ``user`` lacks.

    The second value is why the channel could not answer, and it is kept apart
    from "nothing was found": a cache nobody could look at is unknown, and
    reporting unknown as clean is how an upgrade blocker stays invisible.
    """
    found: list[tuple[str, int]] = []
    for directory in dirs:
        stdout, error = await run(_foreign_count_command(directory, user))
        if error:
            return [], error
        count = _entry_count(stdout)
        if count is None:
            return [], f"the node did not answer the count for {directory}"
        if count:
            found.append((directory, count))
    return found, ""


def _entries(count: int) -> str:
    return (
        f"{FOREIGN_ENTRY_CAP}+ entries"
        if count > FOREIGN_ENTRY_CAP
        else (f"{count} entries" if count != 1 else "1 entry")
    )


async def _check_engine_caches(
    run: Any,
    user: str,
    report: DoctorReport,
    *,
    channel: str,
    repairable: bool,
) -> None:
    """Whether the engine's caches are the operator's, on whichever channel."""
    dirs = _engine_cache_dirs()
    found, error = await _foreign_owned(run, dirs, user)
    if error:
        report.add(Finding(ENGINE_CACHE_CHECK, "unknown", error, channel=channel))
        return
    if not found:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "ok",
                f"{user} owns everything in the {len(dirs)} directories the "
                "engine binds",
                channel,
            )
        )
        return
    named = ", ".join(f"{directory} ({_entries(n)})" for directory, n in found)
    remedy = "run: sudo chown -R $USER " + " ".join(d for d, _ in found)
    report.add(
        Finding(
            ENGINE_CACHE_CHECK,
            "broken",
            f"the engine caches hold files {user} does not own: {named}. "
            "Engines ran as root before 1.28.2 and run as the operator now, so "
            "the next deploy fails with Permission denied inside a cache it "
            "cannot write — and the traceback names a temp file, never this",
            channel=channel,
            verdict=FIXABLE if repairable else NEEDS_HUMAN,
            remedy=remedy,
        )
    )


def _ssh_probe(session: NodeSession) -> Any:
    """The cache probe over SSH: a command, its stdout, and no transport error."""

    async def run(command: str) -> tuple[str, str]:
        result = await session.run(command, timeout=CACHE_PROBE_TIMEOUT)
        return result.stdout, ""

    return run


async def _check_engine_caches_over_agent(
    server: ControlPlaneServer, node_id: str, connected: bool, report: DoctorReport
) -> None:
    """The same check with no SSH at all — which is the control node's case.

    The control node is diagnosed by its own agent and never treated over SSH,
    so this half is read-only by construction: it says what is wrong and hands
    back the ``chown`` line to run there. The transport is ``RunHostProbe``,
    the same operation the pre-flight reads a node's host facts with, so the
    command runs unprivileged under the agent's own user with a hard timeout.
    """
    if not connected:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                "neither SSH nor the agent could be asked about the engine caches",
                channel="agent",
            )
        )
        return

    from spark_pulse.agent.operations import NodeOperations

    ops = NodeOperations(server.hub, node_id)

    async def run(command: str) -> tuple[str, str]:
        try:
            result = await ops.run_host_probe(
                command, timeout_seconds=CACHE_PROBE_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            return "", f"the node's agent could not run the check: {str(exc)[:160]}"
        return str(getattr(result, "stdout", "") or ""), ""

    whoami, error = await run("id -un")
    user = whoami.strip().splitlines()[0] if whoami.strip() else ""
    if error or not user:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                error or "the agent did not say which user it runs as",
                channel="agent",
            )
        )
        return
    # Never ``fixable-here``: the repair needs sudo, this channel is
    # deliberately unprivileged, and the control node is not treated from here.
    await _check_engine_caches(run, user, report, channel="agent", repairable=False)


def _has_sudo_path(caps: NodeCapabilities) -> bool:
    """Whether a privileged command could run at all on this node."""
    sudo = caps.sudo
    if sudo.is_root:
        return True
    return bool(sudo.present and sudo.permitted and not sudo.requiretty)


# ── The node clean-ups ──────────────────────────────────────────────────────
#
# What DGX OS runs that a model server does not need (see
# :mod:`spark_pulse.agent.node_tuning`). Looked at only for the tunings the
# operator selected in Settings, read unprivileged on whichever channel the
# rest of the doctor uses, and changed only when a request names one.


def _agent_run(server: ControlPlaneServer, node_id: str) -> Any:
    """``RunHostProbe`` as the ``(stdout, error)`` callable the checks take."""
    from spark_pulse.agent.operations import NodeOperations

    ops = NodeOperations(server.hub, node_id)

    async def run(command: str) -> tuple[str, str]:
        try:
            result = await ops.run_host_probe(
                command, timeout_seconds=CACHE_PROBE_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            return "", f"the node's agent could not run the check: {str(exc)[:160]}"
        return str(getattr(result, "stdout", "") or ""), ""

    return run


async def _check_tunings_over_agent(
    server: ControlPlaneServer,
    node_id: str,
    connected: bool,
    tunings: Sequence[str],
    report: DoctorReport,
) -> None:
    """The clean-ups with no SSH at all: the control node's case, read-only.

    Never ``fixable-here``: this channel is unprivileged and the control node
    is not treated from here, so a finding carries the commands to run on that
    machine instead.
    """
    if not tunings:
        return
    if not connected:
        for tuning_id in tunings:
            if node_tuning.tuning_for(tuning_id) is not None:
                report.add(
                    Finding(
                        node_tuning.check_name(tuning_id),
                        "unknown",
                        "neither SSH nor the agent could be asked",
                        channel="agent",
                    )
                )
        return
    await _check_tunings(
        _agent_run(server, node_id),
        tunings,
        report,
        channel="agent",
        repairable=False,
    )


async def _check_tunings(
    run: Any,
    tunings: Sequence[str],
    report: DoctorReport,
    *,
    channel: str,
    repairable: bool,
) -> None:
    for tuning_id in tunings:
        tuning = node_tuning.tuning_for(tuning_id)
        if tuning is not None:
            report.add(await _read_tuning(run, tuning, channel, repairable))


def _mib(count: int) -> str:
    return f"{count / 1024**2:.0f} MiB"


def _tuning_commands(
    tuning: node_tuning.Tuning, direction: str, present: tuple[str, ...]
) -> list[str]:
    """The commands for one direction, limited to the units the node has."""
    build = (
        node_tuning.apply_commands
        if direction == "apply"
        else node_tuning.restore_commands
    )
    return build(tuning, present) if tuning.units else build(tuning)


async def _read_tuning(
    run: Any, tuning: node_tuning.Tuning, channel: str, repairable: bool
) -> Finding:
    """One clean-up as this node reads: present, applied, or still costing."""
    check = node_tuning.check_name(tuning.id)
    outputs: list[str] = []
    for command in node_tuning.probe_commands(tuning):
        stdout, error = await run(command)
        if error:
            return Finding(check, "unknown", error, channel=channel)
        outputs.append(stdout)

    info: dict[str, Any] = {
        "id": tuning.id,
        "consequential": tuning.consequential,
        "can_treat": repairable,
    }
    units: list[node_tuning.UnitReading] = []
    held: int | None = None
    present_units: tuple[str, ...] = ()
    if tuning.advisory:
        words = outputs[0].split()
        present = bool(words)
        applied = present and "splash" not in words
        info["cmdline_has_splash"] = "splash" in words
    elif tuning.id == "watermark_boost":
        raw = outputs[0].strip()
        present = raw.isdigit()
        applied = present and int(raw) == 0
        if present:
            info["value"] = int(raw)
    else:
        readings = node_tuning.parse_show(outputs[-1])
        if not readings:
            return Finding(
                check, "unknown", "systemctl did not answer", channel=channel
            )
        wanted = (*tuning.units, *tuning.stop_units)
        units = [readings.get(n) or node_tuning.UnitReading(n) for n in wanted]
        present_units = tuple(u.name for u in units if u.present)
        main = [u for u in units if u.name in tuning.units]
        present = any(u.present for u in main)
        applied = present and not any(u.on for u in main)
        known = [
            u.memory_bytes
            for u in units
            if u.active_state == "active" and u.memory_bytes is not None
        ]
        held = sum(known) if known else None
        if tuning.id == "desktop":
            target = outputs[0].strip()
            info["default_target"] = target
            # A node whose default is the desktop has one to turn off even
            # when gdm3 is not the unit that draws it.
            present = present or target == "graphical.target"
            applied = (
                present and target != "graphical.target" and not any(u.on for u in main)
            )
        if tuning.id == "snapd":
            stdout, error = await run(node_tuning.SNAP_NAMES_COMMAND)
            info["snaps"] = [] if error else node_tuning.parse_snap_list(stdout)

    info["present"] = present
    info["applied"] = applied
    info["memory_bytes"] = held
    info["units"] = [{**u.to_dict(), "present": u.present} for u in units]
    if tuning.advisory:
        info["can_treat"] = False
        info["apply_commands"] = node_tuning.advisory_lines(tuning, "apply")
        info["restore_commands"] = node_tuning.advisory_lines(tuning, "restore")
    else:
        info["apply_commands"] = node_tuning.operator_lines(
            _tuning_commands(tuning, "apply", present_units)
        )
        info["restore_commands"] = node_tuning.operator_lines(
            _tuning_commands(tuning, "restore", present_units)
        )

    if not present:
        return Finding(check, "ok", "not present on this node", channel, tuning=info)
    if applied:
        return Finding(
            check, "ok", f"applied. Undo: {tuning.undo}", channel, tuning=info
        )
    now = f" (holds {_mib(held)} now)" if held else ""
    detail = f"{tuning.frees}{now}. It costs: {tuning.loses}."
    if info.get("snaps"):
        detail += f" Snaps installed: {', '.join(info['snaps'])}."
    return Finding(
        check,
        "warn",
        detail,
        channel,
        verdict=FIXABLE if repairable and not tuning.advisory else NEEDS_HUMAN,
        remedy=("do: " if tuning.advisory else "run: ")
        + (", then " if tuning.advisory else " && ").join(info["apply_commands"])
        + (
            ". To undo: " + ", then ".join(info["restore_commands"])
            if tuning.advisory
            else ""
        ),
        tuning=info,
    )


async def _change_tuning(
    runner: PrivilegedRunner | None,
    finding: Finding,
    direction: str,
    report: DoctorReport,
    no_login: str = "",
) -> None:
    """Apply or restore one clean-up, one privileged command at a time.

    Stops at the first command that fails, so a node is never left with the
    second half of a change and a report that says it was done.
    """
    check = finding.check
    info = finding.tuning or {}
    tuning = node_tuning.tuning_for(str(info.get("id", "")))

    def declined(detail: str) -> None:
        report.repairs.append(Repair(check, "none", False, detail))

    if tuning is None or not info.get("present"):
        return declined("not present on this node")
    applied = bool(info.get("applied"))
    if direction == "apply" and applied:
        return declined("already applied")
    if direction == "restore" and not applied:
        return declined("not applied, so there is nothing to undo")
    if finding.verdict == NEEDS_HUMAN or not info.get("can_treat"):
        return declined(
            f"not attempted ({NEEDS_HUMAN}): run these on that machine: "
            + " && ".join(
                info.get("restore_commands" if applied else "apply_commands", [])
            )
        )
    if runner is None:
        # A clean-up is root commands over SSH: with no login they are a line
        # for a person, never an attempt with nothing to run them through.
        commands = info.get("restore_commands" if applied else "apply_commands", [])
        return report.repairs.append(
            Repair(
                check,
                "none",
                False,
                "not attempted: this needs an SSH login to the node"
                + (f" ({no_login})" if no_login else "")
                + "; run these on that machine: "
                + " && ".join(commands),
                via="human",
            )
        )
    present = tuple(u["name"] for u in info.get("units", []) if u.get("present"))
    done: list[str] = []
    for command in _tuning_commands(tuning, direction, present):
        stdin = (
            node_tuning.WATERMARK_BOOST_CONF
            if command.startswith(f"{node_tuning.TEE} ")
            else None
        )
        try:
            result = await runner.run(
                command, why=f"{direction} {tuning.id}", stdin=stdin
            )
        except SudoDeclined as exc:
            report.repairs.append(
                Repair(check, " && ".join(done) or command, False, exc.reason)
            )
            return
        except BootstrapError as exc:  # a refused password, a dropped session
            report.repairs.append(
                Repair(check, " && ".join(done) or command, False, str(exc))
            )
            return
        if not result.ok:
            detail = (result.stderr or result.stdout).strip()[:200]
            report.repairs.append(
                Repair(check, command, False, detail or f"{command} failed")
            )
            return
        done.append(command)
    verb = "applied" if direction == "apply" else "restored"
    report.repairs.append(Repair(check, " && ".join(done), True, f"{tuning.id} {verb}"))


# ── Treatment ───────────────────────────────────────────────────────────────


async def treat(
    server: ControlPlaneServer,
    node_id: str,
    *,
    access: NodeAccess | None,
    connector: Connector | None = None,
    sudo_password_prompt: Prompt | None = None,
    reverify: bool = True,
    tunings: Sequence[str] = (),
    apply: Sequence[str] = (),
    restore: Sequence[str] = (),
    install_helper: bool = False,
    auth_enabled: bool = False,
) -> DoctorReport:
    """Diagnose, repair what is safely repairable, and check again.

    **How each repair is carried out is decided per repair**
    (:mod:`spark_pulse.agent.doctor_repairs`): the node's helper when it offers
    the action, SSH with sudo when it does not (or the agent is down), the exact
    line for a person when neither can. An SSH login is opened only when a
    planned repair needs one, and the sudo password is asked only when that one
    needs root and the node has no passwordless path. ``access`` is ``None``
    for a node the doctor has no login to (the control node, a peer that
    enrolled without one): the helper and the human lines are what remain.
    ``auth_enabled`` is whether sign-in is on, without which a disruptive
    repair does not ride the helper. Every repair records ``via``.

    ``install_helper`` is the helper's install, which the generic repair never
    runs: it is a treat only when the request names it, as a clean-up is.

    ``apply`` and ``restore`` name node clean-ups to change
    (:mod:`spark_pulse.agent.node_tuning`). They are the only way one is
    changed: the repair of everything else never touches a ``tuning-*``
    finding, so a click on "Repair" cannot turn the desktop off.

    Only findings whose verdict is ``fixable-here`` are acted on. A
    ``needs-a-decision`` finding is never attempted — re-enrolment destroys a
    node's identity and belongs to a person — and a
    ``needs-a-human-on-that-machine`` finding is reported without a doomed
    attempt, because a failed repair reads as a second fault.
    """
    named = list(dict.fromkeys([*tunings, *apply, *restore]))
    report, env = await _diagnose(
        server,
        node_id,
        access=access,
        connector=connector,
        tunings=named,
        auth_enabled=auth_enabled,
    )
    actionable = [
        f for f in report.problems if f.verdict == FIXABLE and f.check not in HELPER_IDS
    ]
    changes = [
        (f, "apply") for i in apply if (f := report.get(node_tuning.check_name(i)))
    ]
    changes += [
        (f, "restore") for i in restore if (f := report.get(node_tuning.check_name(i)))
    ]
    offered = any(f.check in HELPER_IDS and f.install for f in report.findings)
    if install_helper and (not offered or access is None):
        # Decided before any session is opened: nothing to install, so no SSH
        # login and no sudo prompt, and the helper says why once.
        if access is None:
            reason = "installing the helper needs an SSH login to this node"
        else:
            reason = next(
                (
                    f.remedy
                    for f in report.findings
                    if f.check in HELPER_IDS and f.remedy
                ),
                "no helper install is offered for this node",
            )
        report.repairs.append(Repair("helper", "none", False, reason, via="human"))
        install_helper = False
    for finding in report.problems:
        if finding.check in HELPER_IDS:
            continue  # the finding says it; the helper's own line says the rest
        if finding.verdict in (NEEDS_DECISION, NEEDS_HUMAN):
            report.repairs.append(
                Repair(
                    finding.check,
                    "none",
                    False,
                    f"not attempted ({finding.verdict}): {finding.remedy}",
                    via="human" if finding.verdict == NEEDS_HUMAN else "",
                )
            )
    if not actionable and not changes and not install_helper:
        return report

    # The SSH login is for the repairs that need it: not for a helper repair
    # and not for a line.
    plans = {f.check: _transport_for(f, env) for f in actionable}
    needs_ssh = (
        bool(changes)
        or install_helper
        or any(transport == doctor_repairs.SSH for _, transport in plans.values())
    )
    needs_elevation = (
        bool(changes)
        or install_helper
        or any(
            transport == doctor_repairs.SSH and row is not None and row.ssh_privileged
            for row, transport in plans.values()
        )
    )

    skipped = ""
    helper_status = ""
    gate = _SshGate(server, access, connector, sudo_password_prompt)
    try:
        if needs_ssh:
            await gate.open(elevate=needs_elevation)
        for finding in actionable:
            row, transport = plans[finding.check]
            try:
                await _carry_out(
                    server, node_id, finding, row, transport, env, gate, report
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the report is still returned
                logger.warning("doctor: repair of %s failed: %s", finding.check, exc)
                report.repairs.append(
                    Repair(
                        finding.check,
                        "none",
                        False,
                        f"the repair stopped on an error: {exc}",
                    )
                )
        # A clean-up runs privileged commands: the gate is asked with the
        # password offered, never read for whatever step an earlier repair
        # left (which may have been opened without it).
        tuning_step = await gate.open(elevate=True) if changes else None
        for finding, direction in changes:
            try:
                await _change_tuning(
                    tuning_step.runner if tuning_step else None,
                    finding,
                    direction,
                    report,
                    gate.failure,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                report.repairs.append(
                    Repair(finding.check, "none", False, f"stopped on an error: {exc}")
                )
        install_step = await gate.open(elevate=True) if install_helper else None
        if install_helper:
            if install_step is None:
                report.repairs.append(
                    Repair(
                        "helper",
                        "install the helper",
                        False,
                        "installing the helper needs an SSH login to this node"
                        + (f" ({gate.failure})" if gate.failure else ""),
                    )
                )
            else:
                try:
                    helper_status, skipped = await _install_helper_on_request(
                        install_step.session,
                        install_step.runner,
                        install_step.caps,
                        install_step.paths,
                        report,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    report.repairs.append(
                        Repair("helper", "install the helper", False, str(exc))
                    )
    finally:
        await gate.close()

    if reverify:
        try:
            fresh, _ = await _diagnose(
                server,
                node_id,
                access=access,
                connector=connector,
                tunings=named,
                auth_enabled=auth_enabled,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - what was done is still reported
            logger.warning("doctor: the check after the repairs failed: %s", exc)
            report.repairs.append(
                Repair(
                    "doctor",
                    "check again",
                    False,
                    f"the repairs ran, but reading the node afterwards failed: {exc}",
                )
            )
            return report
        if helper_status == "installed":
            # A unit the install started takes a moment to answer: look again
            # before judging it, and say what the install did and what the
            # re-check found as two things.
            for _ in range(HELPER_RECHECKS - 1):
                if not _helper_pending(fresh):
                    break
                await _sleep(HELPER_RECHECK_SECONDS)
                fresh = await _reread_helper(server, node_id, fresh)
            report.repairs.extend(_rechecked(fresh))
        fresh.repairs = report.repairs
        fresh.channels = report.channels
        if helper_status == "unchanged":
            _withdraw_install(fresh)
        if skipped:
            _gate_helper(fresh, skipped)
        return fresh
    if helper_status == "unchanged":
        _withdraw_install(report)
    if skipped:
        _gate_helper(report, skipped)
    return report


def _transport_for(
    finding: Finding, env: doctor_repairs.RepairEnv
) -> tuple[doctor_repairs.RepairAction | None, str]:
    row = doctor_repairs.row_for(finding)
    return row, (doctor_repairs.select(row, env) if row else doctor_repairs.HUMAN)


def _withdraw_install(report: DoctorReport) -> None:
    """Take the install offer off findings an install found nothing to do for."""
    report.findings = [
        replace(f, install=False) if f.install else f for f in report.findings
    ]


async def _reread_helper(
    server: ControlPlaneServer, node_id: str, report: DoctorReport
) -> DoctorReport:
    """Read only the helper again, in place of the report's helper findings
    (the install is over SSH, so the SSH channel is a given)."""
    connection = server.hub.get(node_id)
    fresh = DoctorReport(node_id=node_id)
    await _check_helper(
        server,
        node_id,
        server.ledger.get(node_id),
        fresh,
        facts=connection.facts if connection is not None else None,
        ssh=True,
    )
    report.findings = [
        f for f in report.findings if f.check not in HELPER_IDS
    ] + fresh.findings
    return report


def _helper_pending(report: DoctorReport) -> bool:
    """Whether a helper finding still says something is left to do."""
    return any(
        f.check in HELPER_IDS and (f.status != "ok" or f.install)
        for f in report.findings
    )


def _rechecked(fresh: DoctorReport) -> list[Repair]:
    """What the diagnosis after the install found, one line per unit."""
    return [
        Repair(f.check, "re-check", f.status == "ok" and not f.install, f.detail)
        for f in fresh.findings
        if f.check in HELPER_IDS
    ]


async def _install_helper_on_request(
    session: NodeSession,
    runner: PrivilegedRunner,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: DoctorReport,
) -> tuple[str, str]:
    """Run the helper install, once for both units, because the request named
    it. Returns ``(status, skipped_reason)``: the install's status (empty when
    none ran) and, when it was ``skipped`` (the node cannot take it), the
    reason, so those findings can be handed to a person."""
    from spark_pulse.agent.bootstrap import InstallReport, _install_helper

    install = InstallReport(host=report.host, username=caps.user)
    await _install_helper(session, runner, caps, paths, install, None, "")
    outcome = install.helper or {"status": "failed", "reason": "no outcome"}
    status = str(outcome.get("status"))
    reason = str(outcome.get("reason") or "")
    if status == "unchanged":
        # Already installed and healthy: not a failed repair, and nothing for
        # the install offer to say any more.
        report.repairs.append(
            Repair("helper", "none", True, "already current — nothing to install")
        )
        return status, ""
    report.repairs.append(
        Repair(
            "helper",
            "install the helper",
            status == "installed",
            f"helper {status}" + (f": {reason}" if reason else ""),
        )
    )
    if status == "skipped":
        return status, reason or "the install was skipped"
    return status, ""


@dataclass
class _SshStep:
    """An open SSH login, with what a privileged step needs."""

    server: ControlPlaneServer
    session: NodeSession
    runner: PrivilegedRunner
    caps: NodeCapabilities
    paths: InstallPaths


class _SshGate:
    """The SSH login a treat may need, opened when a step first asks for it and
    never otherwise: a treat whose every repair rides the helper opens none.
    The sudo password is asked once, and only for a step that needs root."""

    def __init__(
        self,
        server: ControlPlaneServer,
        access: NodeAccess | None,
        connector: Connector | None,
        prompt: Prompt | None,
    ) -> None:
        self._server = server
        self._access = access
        self._connector = connector
        self._prompt = prompt
        self.step: _SshStep | None = None
        self._session: NodeSession | None = None
        self._asked = False
        #: Why no login could be made, once one has failed (tried once only).
        self.failure = ""

    async def open(self, *, elevate: bool = False) -> _SshStep | None:
        """The login, or ``None`` when there is no way to make one: no access,
        or a login that failed (said once in ``failure``). It never raises, so a
        repair already made is never lost to a node that went quiet; a step that
        needs root also gets the password offered to the runner."""
        if self._access is None or self.failure:
            return None
        try:
            return await self._open(elevate)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure means no step
            self.failure = f"no SSH login to this node: {exc}"
            logger.info("doctor: %s", self.failure)
            await self.close()
            self.step = None
            self._session = None
            return None

    async def _open(self, elevate: bool) -> _SshStep:
        if self.step is None:
            session = await open_node_session(
                self._server, self._access, connector=self._connector
            )
            self._session = session
            caps = await probe_node(session, username=self._access.username)
            paths = await detect_installation(session, caps) or paths_for("user", caps)
            runner = PrivilegedRunner(session, caps, prompt=self._prompt)
            self.step = _SshStep(self._server, session, runner, caps, paths)
        if (
            elevate
            and not self._asked
            and self._prompt is not None
            and not self.step.caps.sudo.passwordless_all
        ):
            self._asked = True
            self.step.runner.offer_password(
                await self._prompt(f"sudo password for {self.step.caps.user}")
            )
        return self.step

    async def close(self) -> None:
        if self.step is not None:
            self.step.runner.drop()
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:  # noqa: BLE001 - closing a dead session
                logger.debug("doctor: closing the SSH session failed", exc_info=True)


async def _carry_out(
    server: ControlPlaneServer,
    node_id: str,
    finding: Finding,
    row: doctor_repairs.RepairAction | None,
    transport: str,
    env: doctor_repairs.RepairEnv,
    gate: _SshGate,
    report: DoctorReport,
) -> None:
    """One named repair, by the transport chosen for it, falling to the next
    when the first turns out not to be usable (the helper says it is
    unavailable, the login dropped) and never when it was *refused*."""
    check = finding.check
    if row is None:
        report.repairs.append(
            Repair(check, "none", False, "no repair is defined for this finding")
        )
        return
    while True:
        if transport == doctor_repairs.HELPER:
            repair = await _via_helper(server, node_id, finding, row, gate, env)
            if repair is not None:
                report.repairs.append(repair)
                return
            transport = doctor_repairs.after(transport, row, env)
            continue
        if transport == doctor_repairs.SSH:
            step = await gate.open(elevate=row.ssh_privileged)
            if step is not None:
                report.repairs.append(await _via_ssh(finding, row, step))
                return
        line = row.line(finding) or finding.remedy
        if row.id == "reinstall-agent":
            detail = (
                "shipping a new bundle is an install, not a repair; run "
                "install_agent() against this node — it keeps the identity"
            )
        else:
            detail = f"not attempted ({NEEDS_HUMAN}): run this on that machine: {line}"
        report.repairs.append(Repair(check, "none", False, detail, via="human"))
        return


async def _via_ssh(
    finding: Finding, row: doctor_repairs.RepairAction, step: _SshStep
) -> Repair:
    """The row's SSH step: the command the doctor has always run."""
    check = finding.check
    try:
        repair = await _SSH_STEPS[row.id](step, finding)
    except SudoDeclined as exc:
        return Repair(check, finding.remedy, False, exc.reason, via="ssh")
    except BootstrapError as exc:
        return Repair(check, finding.remedy, False, str(exc), via="ssh")
    return replace(repair, via="ssh")


async def _via_helper(
    server: ControlPlaneServer,
    node_id: str,
    finding: Finding,
    row: doctor_repairs.RepairAction,
    gate: _SshGate,
    env: doctor_repairs.RepairEnv,
) -> Repair | None:
    """The row's request to the node's helper. ``None`` says nothing was done
    and the next transport may be tried; anything else is the answer, and a
    refusal is one: the helper owns policy, so it is not retried over SSH."""
    check = finding.check
    ops = NodeOperations(server.hub, node_id)
    step = gate.step
    facts = await _repair_facts(server, node_id, row, step)
    arguments = dict(row.build(facts)) if row.build else {}
    if row.id == "chown-engine-caches" and facts.error:
        # Unknown is not clean: say nothing was done and let the next
        # transport read it for itself.
        logger.info("doctor: cache scan for the helper failed: %s", facts.error)
        return None
    if row.id == "chown-engine-caches" and not facts.foreign_dirs:
        return Repair(
            check,
            "none",
            False,
            "nothing foreign-owned is left in the caches",
            via=doctor_repairs.HELPER,
        )
    if row.id == "enable-linger" and not facts.user:
        return None
    if row.id == "chown-engine-caches" and not arguments.get("dirs"):
        # Everything foreign sits where the helper will not go: nothing to
        # send, so the next transport (or the line) answers for all of it.
        return None
    request = getattr(helper_pb2, row.helper_action)(**arguments)
    shown = f"helper {row.helper_action}({', '.join(f'{k}={v!r}' for k, v in arguments.items())})"
    try:
        reply = await tools.helper.ainvoke(ops, request)
    except tools.helper.HelperUnavailable:
        return None
    except tools.helper.HelperOutcomeUnknown as exc:
        return Repair(
            check,
            shown,
            False,
            f"the helper did not answer, so it may have been carried out: {exc}",
            via=doctor_repairs.HELPER,
        )
    except tools.helper.HelperRefused as exc:
        if exc.kind not in ("REFUSED", "INVALID_ARGUMENT"):
            # UNSUPPORTED (this helper lacks it) and FAILED (it tried and could
            # not) are not policy answers: the next transport may still do it.
            return None
        return Repair(
            check,
            shown,
            False,
            f"the helper refused ({exc.kind}): {exc.detail}",
            via=doctor_repairs.HELPER,
        )
    except Exception as exc:  # noqa: BLE001 - the node or its agent went away
        logger.info(
            "doctor: the helper repair for %s could not be sent: %s", check, exc
        )
        return None
    applied, detail = await _helper_detail(
        row, reply, facts, arguments, gate, _agent_run(server, node_id), env
    )
    return Repair(check, shown, applied, detail, via=doctor_repairs.HELPER)


async def _repair_facts(
    server: ControlPlaneServer,
    node_id: str,
    row: doctor_repairs.RepairAction,
    step: _SshStep | None,
) -> doctor_repairs.RepairFacts:
    """What the node says now, for the arguments: its agent's user, and the
    engine caches still holding files that user does not own."""
    run = _agent_run(server, node_id)
    whoami, error = await run("id -un")
    user = whoami.strip().splitlines()[0] if whoami.strip() and not error else ""
    if not user and step is not None:
        user = step.caps.user
    foreign: tuple[str, ...] = ()
    failed = ""
    if row.id == "chown-engine-caches":
        if not user:
            failed = error or "the agent's user could not be read"
        else:
            found, scan_error = await _foreign_owned(run, _engine_cache_dirs(), user)
            foreign = tuple(directory for directory, _ in found)
            failed = scan_error or ""
    return doctor_repairs.RepairFacts(user=user, foreign_dirs=foreign, error=failed)


async def _helper_detail(
    row: doctor_repairs.RepairAction,
    reply: Any,
    facts: doctor_repairs.RepairFacts,
    arguments: dict[str, Any],
    gate: _SshGate,
    run: Any,
    env: doctor_repairs.RepairEnv,
) -> tuple[bool, str]:
    """Whether the helper's answer is a repair, and what is still owed. Built
    from the outcome: a repair is only said to be done when it was."""
    if row.id == "enable-linger":
        return True, (
            "lingering enabled" if reply.changed else "lingering was already enabled"
        )
    if row.id == "add-docker-group":
        return await _group_outcome(reply, facts, gate, run, env)
    if row.id == "chown-engine-caches":
        return await _caches_outcome(reply, facts, arguments, gate)
    return True, "done"


async def _group_outcome(
    reply: Any,
    facts: doctor_repairs.RepairFacts,
    gate: _SshGate,
    run: Any,
    env: doctor_repairs.RepairEnv,
) -> tuple[bool, str]:
    """The group file as the node reads it, not as the unit says it wrote it.

    The helper unit sees ``/etc/group`` as a single-file bind that goes stale
    when the shadow tools replace the file, so a "success" can be a write to a
    dead copy. ``getent`` runs in the agent's own namespace: if the user is not
    in the group there, the repair did not happen, whatever the helper said.
    """
    user = facts.user or "the agent user"
    out, error = await run("getent group docker")
    listed = out.strip().rsplit(":", 1)[-1].split(",") if out.strip() else []
    if not error and out.strip() and facts.user and facts.user not in listed:
        return False, (
            f"the helper said {user} was added to the docker group, but the node's "
            "group file does not list them (the unit may have been writing a stale "
            "copy; it restarts, so try again, or run "
            f"sudo usermod -aG docker {facts.user})"
        )
    confirmed = (
        ""
        if not error and out.strip()
        else " (not confirmed: the group could not be read)"
    )
    added = (
        f"{user} was added to the docker group"
        if reply.changed
        else "already in the docker group"
    ) + confirmed
    # The group is written; the manager must restart to see it. SSH does that
    # when there is a login (opened now if it is not yet), else it is the line
    # to run. A login that cannot be had is no step.
    # Only where the plan said so: no login, a system unit or root is a line.
    step = None
    if env.manager_restart:
        step = gate.step or await gate.open(elevate=True)
    return True, added + "; " + await _apply_group(step, facts)


async def _caches_outcome(
    reply: Any,
    facts: doctor_repairs.RepairFacts,
    arguments: dict[str, Any],
    gate: _SshGate,
) -> tuple[bool, str]:
    """The cache repair from what happened, per directory: what was changed
    (by the helper or, for a directory outside its rule, over SSH) is a repair
    that happened, with what was refused, skipped or left named beside it;
    nothing changed is not a repair."""
    sent = set(arguments.get("dirs", ()))
    refused = {r.dir: r.reason for r in reply.refused if not r.partial}
    partial = {r.dir: r.reason for r in reply.refused if r.partial}
    # Unsent: outside the helper's rule. Refused: the helper would not walk it
    # (a link in its path, the hub included). The first may go to SSH; the
    # second never does, because the helper said no for a reason.
    unsent = [d for d in facts.foreign_dirs if d not in sent]
    parts: list[str] = []
    over_ssh = False
    if unsent or refused or partial:
        text, over_ssh = await _finish_caches(gate, unsent, refused, partial)
        parts.append(text)
    if reply.skipped:
        shown = ", ".join(f"{e.dir} ({e.reason})" for e in reply.skipped[:5])
        more = reply.skipped_total - min(len(reply.skipped), 5)
        parts.append(
            f"{reply.skipped_total} entries were left alone: {shown}"
            + (f" and {more} more" if more > 0 else "")
            + "; they are shared with other names, so check them before "
            "changing their owner"
        )
    complete = (
        not refused and not partial and not reply.skipped and (not unsent or over_ssh)
    )
    changed = reply.entries_changed > 0 or over_ssh
    if complete and changed:
        head = (
            f"the engine caches are the operator's again ({reply.entries_changed} "
            "entries changed); a deploy can write them"
        )
    elif complete:
        head = "the helper changed nothing: the caches it was sent were already right"
    elif changed:
        head = (
            f"part of the engine caches were given back ({reply.entries_changed} "
            f"entries{': ' + ', '.join(reply.chowned) if reply.chowned else ''}); "
            "the rest is still not the operator's"
        )
    else:
        head = "the helper changed nothing"
    return changed, ". ".join([head, *parts])


async def _finish_caches(
    gate: _SshGate,
    unsent: list[str],
    refused: dict[str, str],
    partial: dict[str, str],
) -> tuple[str, bool]:
    """What the helper left, and whether SSH did the part outside its rule.
    Directories outside the rule are chowned over SSH when there is a login that
    can, else named with the line to run. A directory the helper refused is
    never retried with sudo: it is reported with its reason and the line, for a
    person to decide."""
    parts: list[str] = []
    done = False
    if unsent:
        line = f"run sudo chown -hR $USER {' '.join(unsent)}"
        try:
            step = await gate.open(elevate=True)
        except (SudoDeclined, BootstrapError):
            step = None
        if step is not None:
            action = (
                f"chown -hR {shlex.quote(step.caps.user)}:{shlex.quote(step.caps.user)} "
                + " ".join(_shell_path(d) for d in unsent)
            )
            try:
                result = await step.runner.run(
                    action, why=f"give {', '.join(unsent)} back to {step.caps.user}"
                )
                done = result.ok
            except (SudoDeclined, BootstrapError):
                done = False
        parts.append(
            f"{', '.join(unsent)} given back over SSH"
            if done
            else f"{', '.join(unsent)} is outside what the helper repairs: {line}"
        )
    if refused:
        # Not walked at all: a link in the path. Nothing was changed there and
        # no line is offered, because following the link is what the helper
        # refuses and a person should look at where it points first.
        listed = "; ".join(f"{d} ({reason})" for d, reason in refused.items())
        parts.append(
            f"the helper would not walk {listed}: nothing was changed there; "
            "check where the link points before giving it back by hand"
        )
    if partial:
        # Walked, with some entries the kernel refused to change: the rest is
        # done, and the line is what finishes it.
        listed = "; ".join(f"{d}: {reason}" for d, reason in partial.items())
        parts.append(
            f"some entries could not be changed ({listed}); run "
            f"sudo chown -hR $USER {' '.join(partial)}"
        )
    return ". ".join(parts), done


async def _apply_group(step: _SshStep | None, facts: doctor_repairs.RepairFacts) -> str:
    """The step after a group is written: the user manager must restart to
    pick it up. Until the helper does that (#307) it is an SSH step when there is
    a login, else a line for a person."""
    if step is None or step.paths.scope != "user" or step.caps.uid <= 0:
        uid = step.caps.uid if step is not None and step.caps.uid > 0 else None
        unit = f"user@{uid}.service" if uid else "user@$(id -u).service"
        return (
            f"it takes effect when the user manager restarts: run "
            f"sudo systemctl restart {unit}"
        )
    unit = f"user@{step.caps.uid}.service"
    try:
        restarted = await step.runner.run(
            f"systemctl restart {unit}",
            why=f"apply the docker group to {step.caps.user}'s service manager",
        )
    except (SudoDeclined, BootstrapError):
        # The group is already written: a declined or failed restart is a line
        # for a person, never a lost helper repair.
        return (
            "it takes effect when the user manager restarts: run "
            f"sudo systemctl restart {unit}"
        )
    if restarted.ok:
        return "restarted the user manager, so the agent can run containers now"
    return (
        "it takes effect on the next login, so "
        f"`loginctl terminate-user {step.caps.user}` or a reboot is still needed"
    )


# ── The SSH steps ───────────────────────────────────────────────────────────
#
# The commands the doctor has always run, one per repair row, now reached only
# when the row's transport is SSH.


async def _ssh_restart_agent(step: _SshStep, finding: Finding) -> Repair:
    check = finding.check
    action = f"{step.paths.systemctl} restart {step.paths.unit_name}"
    result = await step.session.run(action, timeout=60)
    if not result.ok:
        action = f"{step.paths.systemctl} enable --now {step.paths.unit_name}"
        result = await step.session.run(action, timeout=60)
    return Repair(
        check,
        action,
        result.ok,
        "restarted the agent" if result.ok else result.stderr.strip()[:200],
    )


async def _ssh_enable_linger(step: _SshStep, finding: Finding) -> Repair:
    action = f"loginctl enable-linger {shlex.quote(step.caps.user)}"
    result = await step.runner.run(action, why=f"enable lingering for {step.caps.user}")
    return Repair(
        finding.check,
        action,
        result.ok,
        "lingering enabled" if result.ok else result.stderr.strip()[:200],
    )


async def _ssh_move_buildkit(step: _SshStep, finding: Finding) -> Repair:
    # Guarded to exactly this signature (the row's ``when``): a corrupt buildkit
    # database is the one docker-daemon failure whose fix is safe to automate —
    # it costs the build cache and nothing a running container holds. Anything
    # else under "docker-socket" that is not the missing group is a daemon down
    # for an unrecognised reason, which stays needs-a-human and is never
    # attempted.
    check = finding.check
    moved = f"/var/lib/docker/buildkit.doctor-{int(time.time())}"
    action = f"mv /var/lib/docker/buildkit {shlex.quote(moved)}"
    result = await step.runner.run(
        action, why="move the corrupt buildkit database aside"
    )
    if not result.ok:
        return Repair(check, action, False, result.stderr.strip()[:200])
    # Two separate elevated calls, not one chained with `&&`: `sudo -n` only
    # covers the command it is given, so the restart needs its own grant exactly
    # like the docker-group repair's two steps do.
    restart = f"systemctl restart {_DOCKER_UNIT}"
    restarted = await step.runner.run(
        restart, why="restart docker with a fresh buildkit database"
    )
    return Repair(
        check,
        f"{action} && {restart}",
        restarted.ok,
        (
            "moved buildkit's database aside and restarted docker; "
            "only the build cache was lost"
            if restarted.ok
            else restarted.stderr.strip()[:200]
        ),
    )


async def _ssh_add_docker_group(step: _SshStep, finding: Finding) -> Repair:
    check, caps, paths, runner = finding.check, step.caps, step.paths, step.runner
    action = f"usermod -aG docker {shlex.quote(caps.user)}"
    result = await runner.run(action, why=f"add {caps.user} to the docker group")
    if not result.ok:
        return Repair(check, action, False, result.stderr.strip()[:200])
    # The group is written; a running manager does not have it until it is
    # restarted, so restart user@<uid> and the agent picks it up. A system-scope
    # agent runs as root and reaches the socket regardless, so there is nothing
    # to restart there.
    if paths.scope != "user":
        detail = (
            "added to the docker group; the system-scope agent runs as root and "
            "reaches Docker directly"
        )
    elif (
        caps.uid > 0
        and (
            await runner.run(
                f"systemctl restart user@{caps.uid}.service",
                why=f"apply the docker group to {caps.user}'s service manager",
            )
        ).ok
    ):
        detail = (
            "added to the docker group and restarted the user manager, "
            "so the agent can run containers now"
        )
    else:
        detail = (
            "added to the docker group; it takes effect on the next login, "
            f"so `loginctl terminate-user {caps.user}` or a reboot is still "
            "needed"
        )
    return Repair(check, action, True, detail)


async def _ssh_chown_caches(step: _SshStep, finding: Finding) -> Repair:
    check = finding.check
    # Re-derived rather than read off the finding: the set to chown is whatever
    # is foreign *now*, and a directory that came right in between the
    # diagnosis and here is one this must not touch.
    found, error = await _foreign_owned(
        _ssh_probe(step.session), _engine_cache_dirs(), step.caps.user
    )
    if error or not found:
        return Repair(
            check,
            "none",
            False,
            error or "nothing foreign-owned is left in the caches",
        )
    user = shlex.quote(step.caps.user)
    targets = " ".join(_shell_path(directory) for directory, _ in found)
    action = f"chown -hR {user}:{user} {targets}"
    result = await step.runner.run(
        action, why=f"give the engine caches back to {step.caps.user}"
    )
    return Repair(
        check,
        action,
        result.ok,
        (
            "the engine caches are the operator's again; a deploy can write them"
            if result.ok
            else result.stderr.strip()[:200]
        ),
    )


async def _ssh_write_sudoers(step: _SshStep, finding: Finding) -> Repair:
    """Write the three drop-ins again with the agent's own installer
    (``install --sudoers-only``): staged, parsed by ``visudo -cf``, then moved
    into place. Idempotent, so the ones already right are written as they
    were."""
    from spark_pulse.agent.bootstrap import InstallReport, install_sudoers_dropins

    install = InstallReport(host="", username=step.caps.user)
    try:
        await install_sudoers_dropins(
            step.session, step.runner, step.caps, step.paths, install
        )
    except (BootstrapError, bundle.MissingAgentBinary) as exc:
        return Repair(
            finding.check, "write the sudoers drop-ins", False, str(exc)[:300]
        )
    if install.concessions:
        return Repair(
            finding.check,
            "write the sudoers drop-ins",
            False,
            "; ".join(c.detail for c in install.concessions)[:300],
        )
    return Repair(
        finding.check,
        "write the sudoers drop-ins",
        True,
        "the three sudoers drop-ins are written again",
    )


async def _ssh_tighten_key(step: _SshStep, finding: Finding) -> Repair:
    action = f"chmod 600 {shlex.quote(step.paths.identity_dir)}/node.key"
    result = await step.session.run(action, timeout=20)
    return Repair(finding.check, action, result.ok, "tightened the private key's mode")


async def _ssh_repush_bundle(step: _SshStep, finding: Finding) -> Repair:
    # Safe only because the *pin* matched: this replaces bytes that are already
    # trusted, and never introduces a new authority.
    await step.session.upload(
        step.server.trust_bundle_pem,
        f"{step.paths.identity_dir}/ca.pem",
        mode=0o644,
    )
    return Repair(
        finding.check, "re-push ca.pem", True, "the pinned bundle was rewritten"
    )


_SSH_STEPS: dict[str, Any] = {
    "restart-agent": _ssh_restart_agent,
    "enable-linger": _ssh_enable_linger,
    "add-docker-group": _ssh_add_docker_group,
    "move-buildkit-database": _ssh_move_buildkit,
    "chown-engine-caches": _ssh_chown_caches,
    "write-agent-sudoers": _ssh_write_sudoers,
    "tighten-identity-key": _ssh_tighten_key,
    "repush-trust-bundle": _ssh_repush_bundle,
}
