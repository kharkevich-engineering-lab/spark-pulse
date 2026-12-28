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
That includes ``engine-cache-ownership``, which the agent counts itself
(``Diagnose``) — unprivileged, which is why the control node's verdict is always
``needs-a-human-on-that-machine`` with the ``chown`` line to run there, while a
peer with a sudo path gets the repair.

**The node-local checks are typed reads the agent takes itself.** The doctor
sends a node no shell: it names which reads it wants (:mod:`spark_pulse.agent.
diagnosis`) and words the typed answers. SSH stays only where the agent cannot
answer: reachability and the identity files, the agent service's own state
(``unit``, ``linger``) when the agent is down, and the repairs. Any other check
reads ``unknown`` when the agent is silent, never by logging in.
"""

from __future__ import annotations

import asyncio
import logging
import plistlib
import shlex
import time
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Sequence
from xml.parsers.expat import ExpatError

from spark_pulse.agent.errors import agent_too_old
from spark_pulse import tools
from spark_pulse.agent import (
    bundle,
    diagnosis,
    doctor_repairs,
    helper_pb2,
    helper_registry,
    known_issues,
    node_tuning,
)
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
    AGENT_SERVICE_CHECKS,
    CheckContext,
    Finding,
    Reads,
    reason_words,
    evaluate_helper,
    served_capabilities,
    helper_cannot_install,
    unknown_helper_findings,
)
from spark_pulse.agent.doctor_checks import fabric as fabric_checks
from spark_pulse.agent.doctor_checks import gpu as gpu_checks
from spark_pulse.agent.doctor_checks import kernel as kernel_checks
from spark_pulse.agent.doctor_checks import node as node_checks_module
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
#: A Mac's python3 may be the stub that offers to install the developer tools.
MAC_REACHABILITY_PROBE = "nc -z -G 3"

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
#: After the helper restarts the agent's user manager (#307) the agent goes
#: down with it: how long its drop is waited for (the helper queues the restart
#: a couple of seconds out so its reply gets away first), and how long the
#: reconnect is, before the re-check judges the repair.
AGENT_DROP_WAIT_SECONDS = 8.0
AGENT_RECONNECT_WAIT_SECONDS = 90.0
AGENT_POLL_SECONDS = 1.0
#: A time service just switched on needs a moment to find its source: the
#: re-check after the ``set-time-sync`` repair looks again this often, for up
#: to this long, before it judges the clock.
TIME_SYNC_VERIFY_SECONDS = 60.0
TIME_SYNC_POLL_SECONDS = 5.0
_sleep = asyncio.sleep
_monotonic = time.monotonic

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
    #: The repair waits on the operator's decision, and naming ``check`` in a
    #: treat's ``force`` is that decision (the dialog's button keys on it).
    decision: bool = False


def _stamp(report: "DoctorReport", start: int, via: str) -> None:
    """Say how the repairs a step appended were carried out, where the step
    itself did not (an error, a declined step, a refusal). A repair that
    already names its transport keeps it."""
    if not via:
        return
    for i in range(start, len(report.repairs)):
        if not report.repairs[i].via:
            report.repairs[i] = replace(report.repairs[i], via=via)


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
    #: When the node booted (unix seconds, good to a few seconds), from an
    #: uptime a read carried; ``None`` when none did. A page uses it to tell a
    #: reboot it was waiting for from one that has not happened.
    booted_at: int | None = None
    #: ``linux`` or ``darwin``: which checks the node has at all.
    system: str = "linux"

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
    report.repairs_plan += [
        plan
        for f in report.findings
        if (plan := doctor_repairs.tuning_plan_entry(f, env)) is not None
    ]
    report.findings = [
        doctor_repairs.settle_tuning(doctor_repairs.settle(f, env), env)
        for f in report.findings
    ]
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
    reads: dict[str, Reads] = {}
    entry = server.ledger.get(node_id)
    connected = server.hub.is_connected(node_id)
    system = _system_of(server, node_id)
    report.system = system
    on_mac = system == "darwin"
    if on_mac:
        tunings = ()  # the clean-ups are of a DGX's Linux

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
        if not on_mac:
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
        unanswered, reads = await _check_catalogue(
            entry,
            report,
            _asker(server, node_id, lost),
            facts=facts,
            system=system,
            fabric=fabric,
            skip_fabric=bool(fabric_error),
            helper_capabilities=_helper_capabilities(inventory.get("helper"), facts),
            tunings=tunings,
            stored_xids=lambda: _stored_xids(_events_node_id(node_id)),
        )
    else:
        # Not connected: nothing but the agent can read these, SSH included.
        fabric, fabric_error = await _fabric_record(node_id, entry)
        unanswered = _agent_did_not_answer(
            entry, fabric, skip_fabric=bool(fabric_error), system=system
        )
    if fabric_error:
        unanswered.update(_fabric_unreadable(fabric_error))
    _explain_outdated(report, reads, node_id, entry)
    report.booted_at = _booted_at(reads)
    _check_certificate(entry, report)

    if access is None:
        _report_engine_caches(report, reads, connected=connected, repairable=False)
        _report_tunings(report, reads, tunings, connected=connected, repairable=False)
        for finding in unanswered.values():
            report.add(finding)
        # The control node is never logged into, so what only a login could
        # look at is not a check it has: "unknown" would never go away there.
        on_control = getattr(entry, "name", "") == CONTROL_NODE_NAME
        for check in () if on_control and connected else _ssh_checks(report):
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
        _report_engine_caches(report, reads, connected=connected, repairable=False)
        _report_tunings(report, reads, tunings, connected=connected, repairable=False)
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
        # The agent service's own state is what the agent cannot say when it is
        # down: those two, and only those, are read over this login when it did
        # not answer. Everything else it did not answer is unknown.
        fallback = AGENT_SERVICE_CHECKS & (
            frozenset(unanswered) if connected else AGENT_SERVICE_CHECKS
        )
        await _check_host(server, session, caps, paths, report, fallback=fallback)
        for check_id, finding in unanswered.items():
            if check_id not in AGENT_SERVICE_CHECKS:
                report.add(finding)
        repairable = _has_sudo_path(caps)
        _report_engine_caches(report, reads, connected=connected, repairable=repairable)
        _report_tunings(
            report, reads, tunings, connected=connected, repairable=repairable
        )
    finally:
        await session.close()
    return report


def _ssh_checks(report: DoctorReport) -> tuple[str, ...]:
    """The checks only SSH can answer.

    With the agent connected the catalogue read the rest through it
    (:func:`_check_catalogue`), so only the identity files and the node's own
    view of the control plane need a login. Without it, the agent service's own
    state needs one too: it is what the agent cannot say when it is down.
    """
    if "agent" in report.channels:
        return SSH_ONLY
    if report.system == "darwin":  # launchd needs no lingering
        return ("unit", *SSH_ONLY)
    return (*sorted(AGENT_SERVICE_CHECKS, key=("unit", "linger").index), *SSH_ONLY)


def _asker(
    server: ControlPlaneServer, node_id: str, lost: list[str] | None = None
) -> Any:
    """The agent's ``Diagnose`` as a callable taking a request and returning the
    typed reads, keyed by the read's name.

    The hub waits longer than the agent's own budgets, so a slow read comes back
    as the agent's ``unknown`` rather than as a hub timeout. A call that got no
    answer — the agent holds the stream and is silent, is gone, or is too old for
    the operation — leaves every read of *that call* unreachable; the first such
    failure is written to ``lost``, which the runtime check shares, so a silent
    agent costs one timeout for the node rather than one per question. An agent
    too old for the operation is told to update, and is not a reason to stop
    asking it other things.
    """
    lost = lost if lost is not None else []
    ops = NodeOperations(server.hub, node_id, timeout=diagnosis.HUB_TIMEOUT)

    async def ask(request: diagnosis.DiagnoseRequest) -> dict[str, Reads]:
        if lost:
            return diagnosis.unreachable(request.checks, lost[0])
        # An entry the agent would refuse spoils the read it belongs to, not
        # the call: say which, send the rest.
        refused = diagnosis.refusals(request)
        if refused:
            sent = diagnosis.without(request, refused)
            answered = await ask(sent) if sent.checks else {}
            request.sent_at, request.received_at = sent.sent_at, sent.received_at
            return {
                **diagnosis.refused_reads(refused),
                **answered,
            }
        request.sent_at = time.time()
        try:
            message = await ops.diagnose(request.to_pb())
            request.received_at = time.time()
        except Exception as exc:  # noqa: BLE001 — every transport failure alike
            reason, outdated = diagnosis.words_of(exc)
            if outdated:
                return diagnosis.unreachable(
                    request.checks,
                    "the node's agent is too old to take this read: update the agent",
                )
            text = f"the node's agent could not run the check: {reason}"
            lost.append(text)
            return diagnosis.unreachable(request.checks, text)
        return diagnosis.reads_of(message, request.checks)

    return ask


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


def _system_of(server: ControlPlaneServer, node_id: str) -> str:
    """``darwin`` or ``linux``: what the node's agent reports, or reported when
    it enrolled. A node that never said is a Linux one."""
    connection = server.hub.get(node_id)
    if connection is not None and tools.node_facts.facts_are_mac(connection.facts):
        return "darwin"
    platform = tools.node_facts.platform_of(node_id)
    return "darwin" if platform.startswith("darwin/") else "linux"


def _agent_did_not_answer(
    entry: Any, fabric: Any, *, skip_fabric: bool = False, system: str = "linux"
) -> dict[str, Finding]:
    """Every applicable check as ``unknown``, for a node whose agent is not
    connected: nothing else can read it, SSH included — except the agent
    service's own state, which a login can say."""

    ctx = CheckContext(
        control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
        fabric=fabric,
        system=system,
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
        if c.id not in AGENT_SERVICE_CHECKS
        and c.runs_on(ctx)
        and not (skip_fabric and c.category == "fabric")
    }
    units = helper_registry.units_on("darwin/arm64" if system == "darwin" else "")
    for finding in unknown_helper_findings("the agent did not answer", units):
        found[finding.check] = finding
    return found


def _events_node_id(node_id: str) -> str:
    """The id the node's events are stored under: the registry record's. For
    the control node that is not its agent's identity, which is what the doctor
    holds."""
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    control = current.control_node_id if current is not None else ""
    if control and node_id == control:
        record = tools.node_registry.self_node()
        if record is not None:
            return record.id
    return node_id


def _stored_xids(node_id: str) -> tuple[tuple[int, float], ...] | None:
    """The ``gpu.xid`` events stored under ``node_id`` in the last 24 h, as
    ``(code, epoch seconds)``; ``None`` when the store could not be read, so a
    failed read is never taken for a quiet node. The code is the event's
    ``detail`` (``xid`` or ``code``); an event that names none is left out.
    Blocking (a database read): callers run it off the event loop."""
    try:
        shown = tools.node_events.history(node_id, limit=500, kind="gpu.xid")
    except Exception as exc:  # noqa: BLE001 - a history that cannot be read says so
        logger.debug("doctor: stored Xid events unreadable for %s: %s", node_id, exc)
        return None
    since = time.time() - gpu_checks.XID_WINDOW_SECONDS
    found: list[tuple[int, float]] = []
    for event in shown.get("events", []):
        detail = event.get("detail") or {}
        code = str(detail.get("xid") or detail.get("code") or "")
        epoch = (event.get("time_unix_ms") or 0) / 1000
        if code.isdigit() and epoch >= since:
            found.append((int(code), epoch))
    return tuple(found)


#: The clean-up the swap finding points at, read on every diagnosis.
SWAPPINESS = "swappiness"


def _stored_baseline(
    node_id: str,
) -> tuple[dict[str, dict[str, float]], float | None]:
    """The health sweep's last numeric readings for ``node_id`` and their age in
    seconds, when they are recent enough to be a baseline (three sweep
    intervals), else none. A node never swept, or a table that cannot be read,
    has no baseline."""
    if not node_id:
        return {}, None
    try:
        before = tools.node_health._stored(node_id)
        every = tools.node_health._interval()
        if before.readings_at is None or every <= 0:
            return {}, None
        age = time.time() - before.readings_at
        if age > 3 * every:
            return {}, None
        return dict(before.readings or {}), age
    except Exception:  # noqa: BLE001 - no baseline is the safe answer
        return {}, None


async def _check_catalogue(
    entry: Any,
    report: DoctorReport,
    ask: Any,
    *,
    facts: Any = None,
    system: str = "linux",
    fabric: Any = None,
    skip_fabric: bool = False,
    helper_capabilities: frozenset[str] = frozenset(),
    tunings: Sequence[str] = (),
    stored_xids: Any = None,
) -> tuple[dict[str, Finding], dict[str, Reads]]:
    """Every catalogued check, read through the agent in one ``Diagnose``.

    Answered checks go on the report. A check the agent did not answer (an agent
    too old for the operation, a dropped call, a timeout) is *not* added: it is
    returned, as the ``unknown`` it is, so the caller can read the agent
    service's own state over SSH when a session is open (the one thing a login
    can say that the agent cannot) and say ``unknown`` for the rest. The second
    value is every read the agent answered, which the engine-cache and clean-up
    reports use too: they are the same call.
    """
    from spark_pulse.agent.doctor_checks import evaluate_reads

    base = CheckContext(
        runtime=report.runtime,
        control_node=getattr(entry, "name", "") == CONTROL_NODE_NAME,
        facts=facts,
        fabric=fabric,
        helper_capabilities=helper_capabilities,
        system=system,
    )
    checks = [
        c
        for c in CHECKS
        if c.runs_on(base) and not (skip_fabric and c.category == "fabric")
    ]
    if stored_xids is not None and any(c.id == "gpu-xid" for c in checks):
        # A database read, and only when the Xid check will be evaluated.
        base = replace(base, stored_xids=await asyncio.to_thread(stored_xids))
    asked = [c.read for c in checks if c.privilege != "helper-read"]
    request = diagnosis.DiagnoseRequest(
        tier="full",
        unit=node_checks_module.UNIT,
        identity_dirs=[
            node_checks_module.USER_IDENTITY_DIR,
            node_checks_module.SYSTEM_IDENTITY_DIR,
        ],
        peers=list(fabric_checks.peers_of(base)),
        counters=list(fabric_checks.COUNTER_NAMES),
        cache_dirs=_engine_cache_dirs(),
        model_dir=_model_dir(),
    )
    request.checks = [*dict.fromkeys(asked)]
    if system == "linux":
        request.tunings = diagnosis.tuning_request(
            dict.fromkeys([*tunings, SWAPPINESS])
        )
        request.checks += ["engine_caches", "tunings"]
    # What the sweep last stored for this node: a delta check compares with it,
    # and the swap read then does not take a second sample of its own.
    previous, age = await asyncio.to_thread(_stored_baseline, getattr(entry, "id", ""))
    request.swap_baseline = "pswpin" in (previous.get("swap") or {})
    reads = await ask(request)
    unanswered: dict[str, Finding] = {}
    now = _clock_midpoint(request, reads)
    for check in checks:
        ctx = replace(base, now=now, previous=previous.get(check.id), previous_age=age)
        found = reads.get(check.read, Reads(reachable=False, error="not asked"))
        finding = evaluate_reads(check, found, ctx, channel="agent")
        if finding is None:
            continue
        silent = not found.reachable or (
            check.id in AGENT_SERVICE_CHECKS and finding.status == "unknown"
        )
        if check.privilege != "helper-read" and silent:
            unanswered[check.id] = finding
        else:
            report.add(finding)
    return unanswered, reads


def light_checks(base: CheckContext) -> list[Any]:
    """The catalogued checks the health sweep runs (#271): the ``light`` tier
    only, none that needs the helper, and the fabric ones only for a node with
    a fabric record. The sweep asks nothing a full diagnosis would add."""
    return [
        c
        for c in CHECKS
        if c.tier == "light" and c.privilege != "helper-read" and c.runs_on(base)
    ]


def light_request(checks: Sequence[Any]) -> diagnosis.DiagnoseRequest:
    """One ``Diagnose`` for ``checks``, at the light tier: no engine caches, no
    clean-ups, no peer pings."""
    return diagnosis.DiagnoseRequest(
        tier="light",
        unit=node_checks_module.UNIT,
        identity_dirs=[
            node_checks_module.USER_IDENTITY_DIR,
            node_checks_module.SYSTEM_IDENTITY_DIR,
        ],
        counters=list(fabric_checks.COUNTER_NAMES),
        model_dir=_model_dir(),
        checks=list(dict.fromkeys(c.read for c in checks)),
    )


def judge_light(
    checks: Sequence[Any],
    reads: dict[str, Reads],
    base: CheckContext,
    request: diagnosis.DiagnoseRequest,
    previous: dict[str, dict[str, float]] | None = None,
    previous_age: float | None = None,
) -> list[Finding]:
    """The findings of ``checks`` over the agent's ``reads``. ``previous`` is
    each check's stored numeric readings (:attr:`Finding.readings`), handed to
    that check as ``ctx.previous`` so a delta check compares with the last
    sweep. Pure: nothing is read from the node here."""
    from spark_pulse.agent.doctor_checks import evaluate_reads

    now = _clock_midpoint(request, reads)
    found: list[Finding] = []
    for check in checks:
        ctx = replace(
            base,
            now=now,
            previous=(previous or {}).get(check.id),
            previous_age=previous_age,
        )
        answer = reads.get(check.read, Reads(reachable=False, error="not asked"))
        finding = evaluate_reads(check, answer, ctx, channel="agent")
        if finding is not None:
            found.append(finding)
    return found


def _booted_at(reads: dict[str, Reads]) -> int | None:
    """The boot time the agent's readings imply, or ``None``."""
    for answer in reads.values():
        uptime = answer.get("uptime_seconds") if answer.reachable else None
        if isinstance(uptime, int) and not isinstance(uptime, bool) and uptime >= 0:
            return round(time.time()) - uptime
    return None


def _explain_outdated(
    report: DoctorReport, reads: dict[str, Reads], node_id: str, entry: Any
) -> None:
    """An agent that predates ``Diagnose`` answers none of the node's reads, so
    most of the report is *unknown*. Say why at the top, naming the node and the
    action, in place of the version line that only said the numbers differed."""
    if not any(diagnosis.OUTDATED_ADVICE in r.error for r in reads.values()):
        return
    name = getattr(entry, "name", "") or node_id
    report.findings = [f for f in report.findings if f.check != "agent-version"]
    if name == CONTROL_NODE_NAME:
        # The control node's agent moves with the package: there is no update
        # action to offer it.
        report.findings.insert(
            0,
            Finding(
                "agent-version",
                "warn",
                f"the agent on {name} is older than this control plane and too old "
                "to take the doctor's reads, so most of this report is unknown",
                channel="agent",
                verdict=NEEDS_HUMAN,
                remedy="upgrade the spark-pulse package on this machine and restart "
                "the service (spark-pulse stop-service, then start-service); the "
                "control node's agent moves with the package",
            ),
        )
        return
    report.findings.insert(
        0,
        Finding(
            "agent-version",
            "warn",
            f"update the agent on {name}: it is too old to take the doctor's "
            "reads, so most of this report is unknown",
            channel="agent",
            verdict=FIXABLE,
            remedy=f"update the agent on {name} (Update agent on the node page, or "
            f"POST /api/nodes/{node_id}/update); it keeps its identity",
        ),
    )


def _clock_midpoint(
    request: diagnosis.DiagnoseRequest, reads: dict[str, Reads]
) -> float:
    """Where the agent's clock reading sits on this machine's clock.

    The agent reads its clock on receipt, and says how long it then took to
    answer (``handled_ms``). What is left of the round trip is the two network
    legs, and the reading was taken one leg after the request was sent, so that
    is the instant it is compared with (the midpoint of the network time, not of
    a call that may have run a minute).
    """
    arrived = request.received_at or time.time()
    if not request.sent_at:
        return arrived
    handled = reads["clock"].get("handled_ms") if "clock" in reads else None
    held = float(handled) / 1000.0 if isinstance(handled, (int, float)) else 0.0
    network = max(0.0, (arrived - request.sent_at) - held)
    return request.sent_at + network / 2.0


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
    mac = report.system == "darwin"
    platform = "darwin/arm64" if mac else str(getattr(facts, "platform", "") or "")
    try:
        ops = NodeOperations(server.hub, node_id, timeout=RUNTIME_PROBE_TIMEOUT)
        units = helper_registry.units_on(platform) if platform else None
        try:
            helper = tools.helper.report_of(await ops.get_helper_status(), units)
        except Exception as exc:  # noqa: BLE001 - unreadable() decides what is a bug
            helper = tools.helper.unreadable(exc, units or helper_registry.UNITS)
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
            mac=mac,
        )
    except Exception as exc:  # noqa: BLE001 - a bug here must not end the doctor
        logger.exception("doctor: reading the helper failed for %s", node_id)
        found = unknown_helper_findings(
            f"the helper could not be read: {str(exc)[:160] or type(exc).__name__}",
            helper_registry.units_on(platform),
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
                "the agent is not connected to the control plane, so the checks "
                "only it can read (the Docker socket, disk, clock, sudo, fabric, "
                "engine caches, versions) were not read: unknown, not fine",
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
    SSH at all. ``lost`` is the guard :func:`_asker` keeps: the first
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
                outdated = agent_too_old(exc)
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
    """The checks that need a login. All read-only.

    The unit and lingering are the agent's own service: the agent says them when
    it answers (the catalogue, see :func:`_check_catalogue`), and only the ids in
    ``fallback`` — the ones it did not — are read here, because a login is the
    one thing that can say how the agent is when the agent is down. Identity and
    reachability are always read here.
    """
    if fallback & AGENT_SERVICE_CHECKS:
        # The same reads the agent would have made, asked over this login;
        # only the findings the agent left unanswered are kept.
        scratch = DoctorReport(node_id=report.node_id, runtime=report.runtime)
        await _check_host_unit(session, caps, paths, scratch)
        for finding in scratch.findings:
            if finding.check in fallback:
                report.add(finding)
    await _check_identity(server, session, paths, report)
    await _check_reachability(server, session, paths, report)


async def _check_host_unit(
    session: NodeSession,
    caps: NodeCapabilities,
    paths: InstallPaths,
    report: DoctorReport,
) -> None:
    """The unit and lingering over SSH: the agent is down."""
    if caps.is_mac:
        printed = await session.run(paths.status_command, timeout=20)
        running = printed.ok and "state = running" in printed.stdout
        state = "running" if running else "loaded but not running"
        report.add(
            Finding("unit", "ok", f"{paths.unit_name} is running", "ssh")
            if running
            else Finding(
                "unit",
                "broken",
                f"{paths.unit_name} is {state if printed.ok else 'not loaded'}",
                channel="ssh",
                verdict=FIXABLE,
                remedy="load the job again",
            )
        )
        return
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


async def _check_reachability(
    server: ControlPlaneServer,
    session: NodeSession,
    paths: InstallPaths,
    report: DoctorReport,
) -> None:
    """Whether the node can open the session port, asked of the node itself."""
    target = await _control_target(session, paths)
    host, _, port = target.rpartition(":")
    probe = MAC_REACHABILITY_PROBE if report.system == "darwin" else REACHABILITY_PROBE
    reach = await session.run(
        f"{probe} {shlex.quote(host or '127.0.0.1')} "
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

    show_mode = "stat -f %Lp" if report.system == "darwin" else "stat -c '%a'"
    mode = await session.run(
        f"{show_mode} {shlex.quote(paths.identity_dir)}/node.key",
        timeout=20,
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
    if paths.unit_path.endswith(".plist"):
        try:
            argv = plistlib.loads(unit.stdout.encode())["ProgramArguments"]
            return str(argv[argv.index("--control") + 1])
        except (ValueError, LookupError, TypeError, AttributeError, ExpatError):
            return ""  # not a plist, or not the agent's
    for line in unit.stdout.splitlines():
        if line.startswith("ExecStart=") and "--control" in line:
            parts = line.split()
            index = parts.index("--control")
            if index + 1 < len(parts):
                return parts[index + 1]
    return ""


# ── The engine caches, and who owns them ────────────────────────────────────


def _engine_cache_dirs() -> list[str]:
    """The directories a deploy binds into the engine container.

    Read from :func:`spark_pulse.tools.native_runtime.engine_cache_dirs`, never
    restated here: a second list would be the one that goes out of date, and a
    cache the deploy mounts but the doctor never looks at is exactly the gap
    this check exists to close.
    """
    from spark_pulse import tools

    # Exactly the list the deploy binds: ``~``-relative under a home, absolute
    # for an ``HF_HOME`` elsewhere, which the agent accepts only when its own
    # environment names the same path.
    return list(tools.native_runtime.engine_cache_dirs())


def _model_dir() -> str:
    """The model cache the deploy binds, never restated here."""
    from spark_pulse import tools

    return str(tools.native_runtime.model_cache_dir())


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


def _report_engine_caches(
    report: DoctorReport,
    reads: dict[str, Reads],
    *,
    connected: bool,
    repairable: bool,
    requested: list[str] | None = None,
) -> None:
    """Whether the engine's caches are the operator's, as the agent counted them.

    ``repairable`` is whether a login to this node has a way to root; the agent
    itself is unprivileged, so with none (the control node, a peer enrolled
    without SSH) the finding carries the ``chown`` line to run there instead.
    """
    if report.system == "darwin":
        return  # no container ran as root, so no cache belongs to it
    read = reads.get("engine_caches")
    if not connected or read is None or not read.reachable:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                (read.error if read is not None and read.error else "")
                or "the agent could not be asked about the engine caches",
                channel="agent",
            )
        )
        return
    rows = read.rows_of("dir")
    if read.status != "ok" and not rows:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                "the agent could not count the engine caches: "
                + (read.error or reason_words(read.reason or "unreadable")),
                channel="agent",
            )
        )
        return
    # Every directory the engine binds must have been answered for: one the
    # agent never reported is a directory nobody looked in.
    wanted = _engine_cache_dirs() if requested is None else requested
    answered_for = {r.subject for r in rows}
    missing = [d for d in wanted if d not in answered_for]
    # A directory the agent could not finish (it timed out, was refused the path,
    # or has a part it may not enter and nothing foreign was seen elsewhere in
    # it) is unknown, never clean.
    unread = [
        r
        for r in rows
        if r.status != "ok"
        or (r.values.get("lower_bound") and not int(r.values.get("count", 0)))
    ]
    user = read.text("user") or "the agent's user"
    found = [
        (r.subject, int(r.values.get("count", 0)), bool(r.values.get("lower_bound")))
        for r in rows
        if r.status == "ok" and int(r.values.get("count", 0))
    ]
    if not found and missing and not unread:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                f"the agent did not report on {missing[0]}"
                + (f" and {len(missing) - 1} more" if len(missing) > 1 else "")
                + ", so the engine caches were not all checked",
                channel="agent",
            )
        )
        return
    if not found and unread:
        first = unread[0]
        why = (
            reason_words(first.reason)
            if first.status != "ok"
            else "a part of it is closed to the agent"
        )
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "unknown",
                f"the agent could not finish counting {first.subject}: {why}",
                channel="agent",
            )
        )
        return
    if not found:
        report.add(
            Finding(
                ENGINE_CACHE_CHECK,
                "ok",
                f"{user} owns everything in the {len(rows)} directories the "
                "engine binds",
                "agent",
            )
        )
        return
    named = ", ".join(
        f"{directory} ({'at least ' if floor else ''}{_entries(n)})"
        for directory, n, floor in found
    )
    if unread or missing:
        named += "; not finished: " + ", ".join([r.subject for r in unread] + missing)
    remedy = "run: sudo chown -R $USER " + " ".join(d for d, _, _ in found)
    report.add(
        Finding(
            ENGINE_CACHE_CHECK,
            "broken",
            f"the engine caches hold files {user} does not own: {named}. "
            "Engines ran as root before 1.28.2 and run as the operator now, so "
            "the next deploy fails with Permission denied inside a cache it "
            "cannot write — and the traceback names a temp file, never this",
            channel="agent",
            verdict=FIXABLE if repairable else NEEDS_HUMAN,
            remedy=remedy,
        )
    )


def _ssh_probe(session: NodeSession) -> Any:
    """The ownership count over SSH, for the *repair* only: a command, its
    stdout, and no transport error. The diagnosis never uses it; the agent
    counts."""

    async def run(command: str) -> tuple[str, str]:
        result = await session.run(command, timeout=CACHE_PROBE_TIMEOUT)
        return result.stdout, ""

    return run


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


def _swappiness_matters(report: DoctorReport, read: Reads | None) -> bool:
    """Whether swappiness is shown though the operator did not select it: the
    node is swapping and this is the setting for it, or it has been applied,
    and whoever applied it needs the way back."""
    swap = report.get("swap")
    if swap is not None and swap.status == "warn" and swap.verdict == NEEDS_DECISION:
        return True
    tuning = node_tuning.tuning_for(SWAPPINESS)
    if read is None or tuning is None or tuning.sysctl is None:
        return False
    return any(
        str(row.values.get(tuning.sysctl.read, "")) == str(tuning.sysctl.value)
        for row in read.rows_of("summary")
        if row.subject == SWAPPINESS
    )


def _report_tunings(
    report: DoctorReport,
    reads: dict[str, Reads],
    tunings: Sequence[str],
    *,
    connected: bool,
    repairable: bool,
) -> None:
    """The clean-ups the operator selected, as the agent read them.

    ``repairable`` is whether a login to this node has a way to root. With none
    (the control node, a peer enrolled without SSH) a finding carries the
    commands to run on that machine instead, and nothing is treated from here.
    """
    read = reads.get("tunings")
    if SWAPPINESS not in tunings and _swappiness_matters(report, read):
        tunings = [*tunings, SWAPPINESS]
    if not tunings:
        return
    if not connected or read is None or not read.reachable or read.status != "ok":
        why = (
            read.error
            if read is not None and read.error
            else "the agent could not be asked"
        )
        for tuning_id in tunings:
            if node_tuning.tuning_for(tuning_id) is not None:
                report.add(
                    Finding(
                        node_tuning.check_name(tuning_id),
                        "unknown",
                        why,
                        channel="agent",
                    )
                )
        return
    for tuning_id in tunings:
        tuning = node_tuning.tuning_for(tuning_id)
        if tuning is not None:
            report.add(_read_tuning(read, tuning, "agent", repairable))
    _display_memory_tip(report, reads)


#: NVIDIA's own pages for the setting (read 2026-12-27). There is no command or
#: EFI variable documented for it, so it is a menu a person opens on that
#: machine, and nothing here writes firmware.
DISPLAY_MEMORY_DOCS = "https://docs.nvidia.com/dgx/dgx-spark-uefi/advanced-tab.html"
DISPLAY_MEMORY_STEPS = (
    "restart the Spark and open its UEFI setup",
    "Advanced > Advanced Menu > Platform Configuration > Display Reserved Memory",
    "choose 0.5 GB (Auto came with the October 2026 release; 2 GB is the default)",
    "save and restart; a value too small can break a connected display",
    DISPLAY_MEMORY_DOCS,
)


def _display_memory_tip(report: DoctorReport, reads: dict[str, Reads]) -> None:
    """A tip, not a reading: a GB10 with no desktop running reserves memory for
    a screen nobody uses, and NVIDIA recommends 0.5 GB for a headless system.

    Whether it is set already cannot be read without root, so this says where
    the setting is and never how much is reserved now. Only where the node is
    a GB10 and the desktop clean-up was read as applied (no desktop runs).
    """
    gpu = reads.get("gpu")
    names = gpu.listing("gpu_names") if gpu is not None else ()
    desktop = report.get(node_tuning.check_name("desktop"))
    if not any("GB10" in name for name in names):
        return
    if desktop is None or not (desktop.tuning or {}).get("applied"):
        return
    report.add(
        Finding(
            node_tuning.check_name("display_memory"),
            "ok",
            "no desktop is running on this GB10, which is not the same as no screen "
            "connected: if none is, NVIDIA recommends 0.5 GB of display memory",
            channel="agent",
            tuning={
                "id": "display_memory",
                "consequential": False,
                "can_treat": False,
                "present": True,
                "applied": False,
                "tip": True,
                "memory_bytes": None,
                "units": [],
                "apply_commands": list(DISPLAY_MEMORY_STEPS),
                "restore_commands": [],
            },
        )
    )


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


def _read_tuning(
    read: Reads, tuning: node_tuning.Tuning, channel: str, repairable: bool
) -> Finding:
    """One clean-up as this node reads: present, applied, or still costing."""
    check = node_tuning.check_name(tuning.id)
    summary = next(
        (r.values for r in read.rows_of("summary") if r.subject == tuning.id), None
    )
    if summary is None:
        return Finding(check, "unknown", "the agent did not read this", channel=channel)

    info: dict[str, Any] = {
        "id": tuning.id,
        "consequential": tuning.consequential,
        "can_treat": repairable,
    }
    units: list[node_tuning.UnitReading] = []
    held: int | None = None
    present_units: tuple[str, ...] = ()
    if tuning.advisory:
        words = list(summary.get("cmdline", ()))
        present = bool(words)
        applied = present and "splash" not in words
        info["cmdline_has_splash"] = "splash" in words
    elif (knob := tuning.sysctl) is not None:
        if knob.read not in summary:
            return Finding(
                check,
                "unknown",
                f"the node's agent is too old to read {knob.key}",
                channel=channel,
            )
        raw = str(summary.get(knob.read, "")).strip()
        present = raw.isdigit()
        applied = present and int(raw) <= knob.value
        if present:
            info["value"] = int(raw)
    else:
        if not summary.get("units_read"):
            return Finding(
                check, "unknown", "systemctl did not answer", channel=channel
            )
        shown = {
            r.values.get("name"): node_tuning.UnitReading(
                name=str(r.values.get("name", "")),
                load_state=str(r.values.get("load_state", "")),
                file_state=str(r.values.get("file_state", "")),
                active_state=str(r.values.get("active_state", "")),
                memory_bytes=(
                    int(r.values["memory_bytes"])
                    if "memory_bytes" in r.values
                    else None
                ),
            )
            for r in read.rows_of("unit")
            if r.subject == tuning.id
        }
        wanted = (*tuning.units, *tuning.stop_units)
        units = [shown.get(n) or node_tuning.UnitReading(n) for n in wanted]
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
            target = str(summary.get("default_target", "")).strip()
            info["default_target"] = target
            # A node whose default is the desktop has one to turn off even
            # when gdm3 is not the unit that draws it.
            present = present or target == "graphical.target"
            applied = (
                present and target != "graphical.target" and not any(u.on for u in main)
            )
        if tuning.id == "snapd":
            info["snaps"] = (
                list(summary.get("snaps", ())) if summary.get("snaps_read") else []
            )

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


def _tuning_precondition(
    finding: Finding, direction: str
) -> tuple[node_tuning.Tuning | None, str]:
    """The catalogue entry a clean-up finding names, and why there is nothing
    to do (``""`` when there is): shared by both ways of changing one."""
    info = finding.tuning or {}
    tuning = node_tuning.tuning_for(str(info.get("id", "")))
    if tuning is None or not info.get("present"):
        return tuning, "not present on this node"
    applied = bool(info.get("applied"))
    if direction == "apply" and applied:
        return tuning, "already applied"
    if direction == "restore" and not applied:
        return tuning, "not applied, so there is nothing to undo"
    return tuning, ""


async def _tuning_via_helper(
    server: ControlPlaneServer,
    node_id: str,
    finding: Finding,
    direction: str,
    report: DoctorReport,
    deferred: list[tuple[Finding, str, str, int]] | None = None,
) -> bool:
    """Apply or restore one clean-up through the node's helper (#308).

    A reply with every step skipped is added to ``deferred`` (finding,
    direction, what was run, steps skipped) and answers ``True`` with no repair
    yet: :func:`_settle_skipped` re-reads all of them once and decides.

    ``True`` when the change was answered (done, refused or declined: a repair
    is on the report); ``False`` when nothing was done and the SSH path may
    still try. A refusal is the helper's policy and is final, as for every
    helper repair. Re-verified by the diagnosis that follows the treat."""
    check = finding.check
    tuning, why_not = _tuning_precondition(finding, direction)
    if tuning is None or why_not:
        report.repairs.append(Repair(check, "none", False, why_not))
        return True
    name = "SetConsequentialTuning" if tuning.consequential else "SetTuning"
    request = getattr(helper_pb2, name)(id=tuning.id, direction=direction)
    shown = f"helper {name}(id={tuning.id!r}, direction={direction!r})"
    try:
        reply = await tools.helper.ainvoke(NodeOperations(server.hub, node_id), request)
    except tools.helper.HelperUnavailable:
        return False
    except tools.helper.HelperOutcomeUnknown as exc:
        report.repairs.append(
            Repair(
                check,
                shown,
                False,
                f"the helper did not answer, so it may have been carried out: {exc}",
                via=doctor_repairs.HELPER,
            )
        )
        return True
    except tools.helper.HelperRefused as exc:
        if tools.helper.is_partial(exc):
            # A step ran and a later one did not: the node is half-changed.
            # Running everything again over SSH would stack a second attempt
            # on an unknown state, so say what ran and stop. Only a file the
            # helper wrote is put back; a unit it already stopped or a target
            # it already set stays as it is.
            report.repairs.append(
                Repair(
                    check,
                    shown,
                    False,
                    "the helper stopped part-way and the node may be half-changed "
                    f"(not retried over SSH): {tools.helper.partial_detail(exc)}"
                    "; unit and target changes already made are not rolled back, "
                    "only files it wrote are put back",
                    via=doctor_repairs.HELPER,
                )
            )
            return True
        if exc.kind not in ("REFUSED", "INVALID_ARGUMENT"):
            return False
        report.repairs.append(
            Repair(
                check,
                shown,
                False,
                f"the helper refused ({exc.kind}): {exc.detail}",
                via=doctor_repairs.HELPER,
            )
        )
        return True
    except Exception as exc:  # noqa: BLE001 - the node or its agent went away
        logger.info("doctor: the helper clean-up for %s was not sent: %s", check, exc)
        return False
    verb = "applied" if direction == "apply" else "restored"
    if reply.steps_run == 0 and reply.steps_skipped:
        # Every step was skipped for want of its unit: the node lacks it, or the
        # sandboxed helper could not see it. Decided after one re-read.
        if deferred is not None:
            deferred.append((finding, direction, shown, reply.steps_skipped))
            return True
        return False
    skipped = (
        f" ({reply.steps_skipped} step(s) skipped: that unit is not on the node)"
        if reply.steps_skipped
        else ""
    )
    report.repairs.append(
        Repair(check, shown, True, f"{tuning.id} {verb}{skipped}", via="helper")
    )
    return True


async def _settle_skipped(
    server: ControlPlaneServer,
    node_id: str,
    deferred: list[tuple[Finding, str, str, int]],
    report: DoctorReport,
    *,
    access: NodeAccess | None,
    connector: Connector | None,
    auth_enabled: bool,
) -> list[tuple[Finding, str]]:
    """Decide the clean-ups whose helper reply skipped every step, from one
    fresh reading of them all. One that now passes is applied (the target is
    not on the node); the rest are returned for the SSH path.

    A reading counts only when it is real: the finding carries its tuning and
    is not ``unknown``."""
    if not deferred:
        return []
    fresh: DoctorReport | None = None
    try:
        fresh, _ = await _diagnose(
            server,
            node_id,
            access=access,
            connector=connector,
            tunings=[f.tuning["id"] for f, *_ in deferred if f.tuning],
            auth_enabled=auth_enabled,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.info("doctor: re-reading the skipped clean-ups failed: %s", exc)
    retry: list[tuple[Finding, str]] = []
    for finding, direction, shown, steps in deferred:
        info = finding.tuning or {}
        tid = str(info.get("id", ""))
        again = fresh.get(finding.check) if fresh is not None else None
        real = (
            again is not None and again.tuning is not None and again.status != "unknown"
        )
        if (
            direction == "restore"
            and finding.tuning is not None
            and finding.status != "unknown"
            and info.get("applied") is False
        ):
            # ``info`` is the pre-treat reading: a setting that was never
            # applied has nothing to restore, whatever the re-read says.
            report.repairs.append(
                Repair(
                    finding.check,
                    shown,
                    True,
                    f"{tid} nothing to restore: it was not applied",
                    via=doctor_repairs.HELPER,
                )
            )
            continue
        if real and direction == "apply":
            passes = again.status == "ok"
        elif real:
            passes = not (again.tuning or {}).get("applied")
        else:
            passes = False
        if passes:
            verb = "applied" if direction == "apply" else "restored"
            report.repairs.append(
                Repair(
                    finding.check,
                    shown,
                    True,
                    f"{tid} {verb}: the target is not on the node "
                    f"({steps} step(s) skipped)",
                    via=doctor_repairs.HELPER,
                )
            )
        else:
            logger.info(
                "doctor: the helper ran no step of %s %s (%d skipped); trying SSH",
                direction,
                tid,
                steps,
            )
            retry.append((finding, direction))
    return retry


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
    tuning, why_not = _tuning_precondition(finding, direction)

    def declined(detail: str) -> None:
        report.repairs.append(Repair(check, "none", False, detail))

    if tuning is None or why_not:
        return declined(why_not)
    applied = bool(info.get("applied"))
    if finding.verdict == NEEDS_HUMAN or not info.get("can_treat"):
        return report.repairs.append(
            Repair(
                check,
                "none",
                False,
                f"not attempted ({NEEDS_HUMAN}): run these on that machine: "
                + " && ".join(
                    info.get("restore_commands" if applied else "apply_commands", [])
                ),
                via="human",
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
        stdin = node_tuning.tee_input(command)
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
    force: Sequence[str] = (),
    fixes: Sequence[str] = (),
    unfixes: Sequence[str] = (),
    progress: dict[str, bool] | None = None,
) -> DoctorReport:
    """Diagnose, repair what is safely repairable, and check again.

    ``progress`` is filled in for a caller that wants to know how far a treat
    that raised got: ``steps_started`` is set just before the first repair step
    runs, so a failure without it happened while only reading.

    ``fixes`` and ``unfixes`` name the fix of a ``needs-a-decision`` finding to
    write or to take away (``kho-off``, :mod:`spark_pulse.agent.known_issues`):
    a decision is carried out only when a person names it, the transport is the
    row's (helper only with sign-in on, then SSH, then the lines), and nothing
    here ever reboots the node.

    ``force`` names the checks (or repair ids) whose Docker restart the operator
    decides to make over whatever it is still running: a restart the helper
    answered ``NEEDS_DECISION`` (a managed container is running, or Docker could
    not be asked) is reported ``needs-a-decision`` and goes ahead only when the
    treat is sent again naming that check. The doctor never sets it.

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
    if progress is not None:
        # Reads only so far; a caller that never sees this set reads "touched".
        progress["steps_started"] = False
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
    kernel_jobs = _kernel_jobs(report, fixes, unfixes)
    for finding, fix, enabled in kernel_jobs:
        if finding is None:
            report.repairs.append(_fix_not_offered(fix, enabled, report))
    # Only a fix some finding offers can need a login or a prompt.
    kernel_jobs = [job for job in kernel_jobs if job[0] is not None]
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
    chosen = {(job[1], job[2]) for job in kernel_jobs if job[0] is not None}
    for finding in report.problems:
        if finding.check in HELPER_IDS:
            continue  # the finding says it; the helper's own line says the rest
        state, named = kernel_checks.fix_of(finding)
        # A finding is named only for the direction it offers: an apply
        # offered here is still "not attempted" when only a restore was asked.
        if (named, state == kernel_checks.OFFERED) in chosen:
            continue  # named: it is carried out below, not "not attempted"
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
    if not actionable and not changes and not install_helper and not kernel_jobs:
        return report

    # The SSH login is for the repairs that need it: not for a helper repair
    # and not for a line.
    plans = {f.check: _transport_for(f, env) for f in actionable}
    # The group repair, whose user-manager restart takes the agent down, goes
    # last: nothing after it has an agent to ask.
    actionable.sort(
        key=lambda f: getattr(plans[f.check][0], "id", "") == "add-docker-group"
    )
    # A clean-up goes through the helper when it offers the action (the
    # consequential class only while sign-in is on); the rest are SSH with sudo,
    # or a line, as they always were.
    helper_changes = [
        c for c in changes if not doctor_repairs.tuning_helper_blocked(c[0], env)
    ]
    ssh_changes = [c for c in changes if c not in helper_changes]
    needs_ssh = (
        bool(ssh_changes)
        or install_helper
        or any(transport == doctor_repairs.SSH for _, transport in plans.values())
    )
    needs_elevation = (
        bool(ssh_changes)
        or install_helper
        or any(
            transport == doctor_repairs.SSH and row is not None and row.ssh_privileged
            for row, transport in plans.values()
        )
    )

    if progress is not None:
        progress["steps_started"] = True

    deferred: list[tuple[Finding, str, str, int]] = []

    skipped = ""
    helper_status = ""
    gate = _SshGate(server, access, connector, sudo_password_prompt)
    try:
        # Clean-ups first: a repair after them may restart the agent's manager.
        for finding, direction in helper_changes:
            mark = len(report.repairs)
            try:
                answered = await _tuning_via_helper(
                    server, node_id, finding, direction, report, deferred
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                report.repairs.append(
                    Repair(finding.check, "none", False, f"stopped on an error: {exc}")
                )
                _stamp(report, mark, doctor_repairs.HELPER)
                continue
            _stamp(report, mark, doctor_repairs.HELPER)
            if not answered:
                # The helper could not do it: SSH with sudo still may.
                ssh_changes.append((finding, direction))
        ssh_changes.extend(
            await _settle_skipped(
                server,
                node_id,
                deferred,
                report,
                access=access,
                connector=connector,
                auth_enabled=auth_enabled,
            )
        )
        if needs_ssh:
            await gate.open(elevate=needs_elevation)
        for finding in actionable:
            row, transport = plans[finding.check]
            mark = len(report.repairs)
            try:
                await _carry_out(
                    server,
                    node_id,
                    finding,
                    row,
                    transport,
                    env,
                    gate,
                    report,
                    force=force,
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
            _stamp(report, mark, transport)
        for finding, fix, enabled in kernel_jobs:
            if finding is None:
                continue
            mark = len(report.repairs)
            await _carry_out_fix(
                server, node_id, finding, fix, enabled, env, gate, report
            )
            _stamp(
                report,
                mark,
                doctor_repairs.select(
                    doctor_repairs.row_named("set-kernel-snippet"), env
                ),
            )
        # A clean-up runs privileged commands: the gate is asked with the
        # password offered, never read for whatever step an earlier repair
        # left (which may have been opened without it).
        tuning_step = await gate.open(elevate=True) if ssh_changes else None
        for finding, direction in ssh_changes:
            mark = len(report.repairs)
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
            _stamp(report, mark, doctor_repairs.SSH)
        install_step = await gate.open(elevate=True) if install_helper else None
        mark = len(report.repairs)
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
            _stamp(report, mark, doctor_repairs.SSH)
    finally:
        await gate.close()

    if reverify:
        if gate.agent_restarting:
            await _await_agent_restart(server, node_id)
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
        if any(r.check == "time-sync" and r.applied for r in report.repairs):
            await _verify_time_sync(server, node_id, fresh, report)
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
        _unconfirmed(fresh, report.repairs)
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


#: Checks whose re-read judges their repair at once. Others legitimately keep
#: warning until a sign-in or a restart (the docker group), so a re-read that
#: still warns says nothing about them.
CONFIRMED_AT_ONCE = frozenset({"agent-privilege"})


def _unconfirmed(fresh: "DoctorReport", repairs: list[Repair]) -> None:
    """A repair whose own check still fails on the re-read did not work.

    A step can carry out without an error and leave the finding where it was
    (a drop-in rewritten that the check still does not see); calling that
    applied tells the operator it worked when the page beside it says it did
    not. For the checks in :data:`CONFIRMED_AT_ONCE`, a repair whose ``verify``
    check reads ``warn`` or ``broken`` afterwards is reported as not applied,
    with what the check says now.
    """
    still = {f.check: f for f in fresh.findings if f.status in ("warn", "broken")}
    verifies = {
        check: row.verify
        for row in doctor_repairs.REPAIRS
        if row.verify
        for check in row.checks
    }
    for i, repair in enumerate(repairs):
        if not repair.applied or repair.check not in CONFIRMED_AT_ONCE:
            continue
        finding = still.get(verifies.get(repair.check, ""))
        if finding is None:
            continue
        repairs[i] = Repair(
            repair.check,
            repair.action,
            False,
            f"{repair.detail}; but the check afterwards still reads: {finding.detail}",
            via=repair.via,
            decision=repair.decision,
        )


async def _verify_time_sync(
    server: ControlPlaneServer,
    node_id: str,
    fresh: DoctorReport,
    report: DoctorReport,
) -> None:
    """Look at the clock again after ``set-time-sync`` until it is synchronised.

    A time service just switched on needs a moment to find its source, so the
    one read the re-check made is not the verdict. Only the ``time-sync`` read is
    repeated (not the whole catalogue), the whole wait has one monotonic
    deadline of :data:`TIME_SYNC_VERIFY_SECONDS` that the reads themselves count
    against, and an ``unknown`` answer (the agent is gone) ends it at once. When
    the deadline passes the repair stands as applied and the re-check is said to
    be pending: a first sync that is late is not a failed repair.
    """
    from spark_pulse.agent.doctor_checks import evaluate_reads

    check = next(c for c in CHECKS if c.id == "time-sync")
    ask = _asker(server, node_id)
    deadline = _monotonic() + TIME_SYNC_VERIFY_SECONDS
    while True:
        current = fresh.get("time-sync")
        if current is None or current.status in ("ok", "unknown"):
            return
        left = deadline - _monotonic()
        if left <= 0:
            break
        await _sleep(min(TIME_SYNC_POLL_SECONDS, left))
        request = diagnosis.DiagnoseRequest(tier="full", checks=[check.read])
        try:
            reads = await ask(request)
            found = evaluate_reads(
                check,
                reads.get(check.read, Reads(reachable=False, error="not asked")),
                CheckContext(),
                channel="agent",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - judged on what was read
            logger.warning("doctor: the time-sync re-check failed: %s", exc)
            return
        if found is None or found.status == "unknown":
            return
        if found.status == "broken":
            return
        fresh.findings = [
            found if f.check == "time-sync" else f for f in fresh.findings
        ]
    report.repairs.append(
        Repair(
            "time-sync",
            "re-check",
            True,
            "the time service is switched on; the clock has not synchronised "
            f"within {int(TIME_SYNC_VERIFY_SECONDS)}s, so the re-check is still "
            "pending (the first sync can take longer): look again shortly",
        )
    )


async def _await_agent_restart(server: ControlPlaneServer, node_id: str) -> None:
    """Wait for the agent to drop and come back after its user manager was
    restarted, so the re-check reads the node as it is now. A drop that is
    never seen (the restart did not take) ends the first wait; an agent that
    does not return ends the second, and the re-check says what it can read."""
    waited = 0.0
    while server.hub.is_connected(node_id) and waited < AGENT_DROP_WAIT_SECONDS:
        await _sleep(AGENT_POLL_SECONDS)
        waited += AGENT_POLL_SECONDS
    waited = 0.0
    while not server.hub.is_connected(node_id):
        if waited >= AGENT_RECONNECT_WAIT_SECONDS:
            logger.info("doctor: the agent of %s did not reconnect in time", node_id)
            return
        await _sleep(AGENT_POLL_SECONDS)
        waited += AGENT_POLL_SECONDS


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
    #: The user the node's agent runs as, as the agent reported it: the owner the
    #: engine caches are given back to, whoever the SSH login is.
    agent_user: str = ""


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
        #: A helper repair restarted the agent's user manager: the agent is
        #: about to drop, and the re-check waits for it to come back.
        self.agent_restarting = False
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
    *,
    force: Sequence[str] = (),
    choice: tuple[str, bool] | None = None,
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
            repair = await _via_helper(
                server, node_id, finding, row, gate, env, force=force, choice=choice
            )
            if repair is not None:
                report.repairs.append(repair)
                return
            transport = doctor_repairs.after(transport, row, env)
            continue
        if transport == doctor_repairs.SSH:
            step = await gate.open(elevate=row.ssh_privileged)
            if step is not None:
                if row.id == "chown-engine-caches":
                    step.agent_user = (
                        await _repair_facts(server, node_id, row, None, walk=False)
                    ).user
                report.repairs.append(await _via_ssh(finding, row, step, choice))
                return
        line = (
            row.human_line(
                finding,
                enabled=choice[1] if choice else True,
                control_node=env.control_node,
            )
            or finding.remedy
        )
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
    finding: Finding,
    row: doctor_repairs.RepairAction,
    step: _SshStep,
    choice: tuple[str, bool] | None = None,
) -> Repair:
    """The row's SSH step: the command the doctor has always run."""
    check = finding.check
    try:
        if choice is not None:
            repair = await _ssh_set_kernel_snippet(step, finding, *choice)
        else:
            repair = await _SSH_STEPS[row.id](step, finding)
    except SudoDeclined as exc:
        return Repair(check, finding.remedy, False, exc.reason, via="ssh")
    except BootstrapError as exc:
        return Repair(check, finding.remedy, False, str(exc), via="ssh")
    return replace(repair, via="ssh")


def _forced(
    force: Sequence[str], finding: Finding, row: doctor_repairs.RepairAction
) -> bool:
    """Whether the operator's ``force`` names this finding's check or this
    repair: a decision about one repair, never about the whole treat."""
    return finding.check in force or row.id in force


#: The helper actions that restart Docker, and the words a helper built before
#: ``NEEDS_DECISION`` existed used for that gate's refusal. The helper is
#: installed apart from the control plane, so an older one answers the gate
#: ``REFUSED``; read that as the decision it is, so ``force`` is still offered.
_GATED_RESTARTS = ("RestartDocker", "MoveAsideBuildkitDb")
_LEGACY_GATE_MARK = "decide, then send it forced"


def _legacy_gate(row: doctor_repairs.RepairAction, exc: Exception) -> bool:
    """Whether an older helper's ``REFUSED`` is the restart gate's decision."""
    return (
        row.helper_action in _GATED_RESTARTS
        and getattr(exc, "kind", "") == "REFUSED"
        and _LEGACY_GATE_MARK in str(getattr(exc, "detail", ""))
    )


async def _via_helper(
    server: ControlPlaneServer,
    node_id: str,
    finding: Finding,
    row: doctor_repairs.RepairAction,
    gate: _SshGate,
    env: doctor_repairs.RepairEnv,
    *,
    force: Sequence[str] = (),
    choice: tuple[str, bool] | None = None,
) -> Repair | None:
    """The row's request to the node's helper. ``None`` says nothing was done
    and the next transport may be tried; anything else is the answer, and a
    refusal is one: the helper owns policy, so it is not retried over SSH."""
    check = finding.check
    ops = NodeOperations(server.hub, node_id)
    step = gate.step
    facts = replace(
        await _repair_facts(server, node_id, row, step),
        force=_forced(force, finding, row),
    )
    if choice is not None:
        facts = replace(facts, choice=choice[0], enabled=choice[1])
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
    if choice is not None:
        shown = f"helper {row.helper_action}(id={choice[0]!r}, enabled={choice[1]})"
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
        if tools.helper.is_partial(exc):
            # A step ran and a later one did not: running it all again over SSH
            # would stack a second attempt on a node in an unknown state.
            return Repair(
                check,
                shown,
                False,
                "the helper stopped part-way and the node may be half-changed "
                f"(not retried over SSH): {tools.helper.partial_detail(exc)}",
                via=doctor_repairs.HELPER,
            )
        if exc.kind not in ("REFUSED", "INVALID_ARGUMENT", "NEEDS_DECISION"):
            # UNSUPPORTED (this helper lacks it) and FAILED (it tried and could
            # not) are not policy answers: the next transport may still do it.
            return None
        if exc.kind == "NEEDS_DECISION" or _legacy_gate(row, exc):
            # The one refusal that force changes (the helper says so by its
            # kind), offered for this check only.
            return Repair(
                check,
                shown,
                False,
                f"{NEEDS_DECISION}: {exc.detail}; treat again with "
                f'force: ["{check}"] to restart it over whatever it is still '
                "running",
                via=doctor_repairs.HELPER,
                decision=True,
            )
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
        row, reply, facts, arguments, gate, _asker(server, node_id), env, ops
    )
    return Repair(check, shown, applied, detail, via=doctor_repairs.HELPER)


async def _repair_facts(
    server: ControlPlaneServer,
    node_id: str,
    row: doctor_repairs.RepairAction,
    step: _SshStep | None,
    *,
    walk: bool = True,
) -> doctor_repairs.RepairFacts:
    """What the node says now, for the arguments: its agent's user, and (when
    ``walk``) the engine caches still holding files that user does not own. A
    caller that only needs the user asks for no walk."""
    chown = row.id == "chown-engine-caches" and walk
    reads = await _asker(server, node_id)(
        diagnosis.DiagnoseRequest(
            checks=["agent_identity", *(["engine_caches"] if chown else [])],
            cache_dirs=_engine_cache_dirs() if chown else [],
        )
    )
    who = reads["agent_identity"]
    user = who.text("user") if who.reachable and who.status == "ok" else ""
    read = reads["engine_caches"] if chown else who
    answered = read.reachable and read.status == "ok"
    if not user and step is not None:
        user = step.caps.user
    foreign: tuple[str, ...] = ()
    failed = ""
    if chown:
        if not user:
            failed = read.error or "the agent's user could not be read"
        elif not answered:
            failed = read.error or "the agent could not count the engine caches"
        else:
            rows = read.rows_of("dir")
            unread = [r.subject for r in rows if r.status != "ok"] + [
                d for d in _engine_cache_dirs() if d not in {r.subject for r in rows}
            ]
            if unread:
                # A directory that could not be counted is a warning, not a
                # reason to leave the ones that were counted foreign alone.
                logger.warning("doctor: engine caches not counted: %s", unread)
            foreign = tuple(
                r.subject
                for r in rows
                if r.status == "ok" and int(r.values.get("count", 0))
            )
    return doctor_repairs.RepairFacts(user=user, foreign_dirs=foreign, error=failed)


async def agent_user_of(server: ControlPlaneServer, node_id: str) -> str:
    """The account the node's agent runs as, as the agent says it; ``""`` when
    it could not be asked."""
    try:
        reads = await _asker(server, node_id)(
            diagnosis.DiagnoseRequest(checks=["agent_identity"])
        )
        who = reads["agent_identity"]
        return who.text("user") if who.reachable and who.status == "ok" else ""
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - unknown is an answer here
        logger.info("the agent user of %s could not be read", node_id, exc_info=True)
        return ""


async def _helper_detail(
    row: doctor_repairs.RepairAction,
    reply: Any,
    facts: doctor_repairs.RepairFacts,
    arguments: dict[str, Any],
    gate: _SshGate,
    ask: Any,
    env: doctor_repairs.RepairEnv,
    ops: Any = None,
) -> tuple[bool, str]:
    """Whether the helper's answer is a repair, and what is still owed. Built
    from the outcome: a repair is only said to be done when it was."""
    if row.id == "enable-linger":
        return True, (
            "lingering enabled" if reply.changed else "lingering was already enabled"
        )
    if row.id == "add-docker-group":
        return await _group_outcome(reply, facts, gate, ask, env, ops)
    if row.id == "move-buildkit-database" and reply.restart_failed:
        # The move is done and the database is aside: nothing is retried over
        # it (a second move would find none), so no next transport either.
        return False, (
            f"moved buildkit's database aside to {reply.moved_to}, but restarting "
            f"docker failed: {reply.restart_error}; run "
            "sudo systemctl restart docker on that machine"
        )
    if row.id == "move-buildkit-database":
        return True, (
            f"moved buildkit's database aside to {reply.moved_to} and restarted "
            "docker; only the build cache was lost" + _stopped(reply)
        )
    if row.id == "restart-docker":
        return True, "restarted docker" + _stopped(reply)
    if row.id == "enable-gpu-persistence":
        return _persistence_outcome(reply)
    if row.id == "chown-engine-caches":
        return await _caches_outcome(reply, facts, arguments, gate)
    if row.id == "set-time-sync":
        return True, (
            "the node's time service is switched on"
            if reply.enabled
            else "the node's time service still reads off"
        )
    if row.id == "set-serving-power":
        return reply.sleep_minutes == 0, (
            "this Mac no longer sleeps by itself on mains power"
            if reply.sleep_minutes == 0
            else f"pmset still says {reply.sleep_minutes} minutes"
        )
    if row.id == "set-kernel-snippet":
        return True, _snippet_outcome(reply)
    return True, "done"


def _persistence_outcome(reply: Any) -> tuple[bool, str]:
    """What the helper observed, not what it promised: the mode is only said to
    be on when it was read back as on, and a reboot is only said to be survived
    when the daemon is what set it."""
    unit = reply.method == "nvidia-persistenced"
    if reply.observed == "enabled":
        if unit and reply.flag_run:
            return True, (
                "enabled nvidia-persistenced.service, but the daemon left "
                "persistence mode off, so nvidia-smi -pm 1 set it as well: it "
                "lasts until the next boot unless the daemon is allowed to "
                "set it"
            )
        if unit:
            return True, (
                "enabled nvidia-persistenced.service and read persistence mode "
                "back as enabled: it survives a reboot"
            )
        if getattr(reply, "manager_unanswered", False):
            return True, (
                "ran nvidia-smi -pm 1 and read persistence mode back as enabled, "
                "but systemd did not answer about nvidia-persistenced.service, so "
                "it is not known whether it survives a reboot: check the node "
                "again"
            )
        return True, (
            "ran nvidia-smi -pm 1 and read persistence mode back as enabled: it "
            "lasts until the next boot, as no nvidia-persistenced unit was found"
        )
    if reply.observed == "unknown":
        # The change was made and could not be read back (the helper ran out of
        # time, or the driver would not answer): said as it is, and not run
        # again another way over a unit already enabled.
        return False, (
            f"{'enabled the unit' if unit else 'ran nvidia-smi -pm 1'}"
            f"{' and nvidia-smi -pm 1' if unit and reply.flag_run else ''}, but "
            "persistence mode could not be read back, so whether it took "
            "effect is not known; check the node again"
        )
    return False, (
        f"{'enabled the unit' if unit else 'ran nvidia-smi -pm 1'}"
        f"{' and nvidia-smi -pm 1' if unit and reply.flag_run else ''}, but "
        f"persistence mode reads back as {reply.observed or 'unknown'}, not enabled"
    )


async def _group_outcome(
    reply: Any,
    facts: doctor_repairs.RepairFacts,
    gate: _SshGate,
    ask: Any,
    env: doctor_repairs.RepairEnv,
    ops: Any = None,
) -> tuple[bool, str]:
    """The group file as the node reads it, not as the unit says it wrote it.

    The helper unit sees ``/etc/group`` as a single-file bind that goes stale
    when the shadow tools replace the file, so a "success" can be a write to a
    dead copy. The agent reads the group file in its own namespace: if the user
    is not in the group there, the repair did not happen, whatever the helper
    said.
    """
    user = facts.user or "the agent user"
    # The cheap read: who the agent is and what groups its account has, not the
    # whole docker-socket probe (a `docker version`, the unit, maybe a journal).
    read = (await ask(diagnosis.DiagnoseRequest(checks=["agent_identity"])))[
        "agent_identity"
    ]
    # An answer that did not read the account's groups confirms nothing, and
    # refutes nothing either.
    answered = (
        read.reachable and read.status == "ok" and read.flag("account_groups_read")
    )
    if not answered and "account_groups_read" not in read.values:
        # Only an older agent's identity read leaves the key out altogether
        # (a current one says false when it could not read): its docker_socket
        # read may carry the groups, so ask that before saying "not confirmed".
        # The first read stays the one the failure is worded from.
        fallback = (await ask(diagnosis.DiagnoseRequest(checks=["docker_socket"]))).get(
            "docker_socket"
        )
        if (
            fallback is not None
            and fallback.reachable
            and fallback.flag("account_groups_read")
        ):
            read, answered = fallback, True
    listed = read.listing("account_groups")
    if answered and facts.user and "docker" not in listed:
        return False, (
            f"the helper said {user} was added to the docker group, but the node's "
            "group file does not list them (the unit may have been writing a stale "
            "copy; it restarts, so try again, or run "
            f"sudo usermod -aG docker {facts.user})"
        )
    confirmed = "" if answered else " (not confirmed: the group could not be read)"
    added = (
        f"{user} was added to the docker group"
        if reply.changed
        else "already in the docker group"
    ) + confirmed
    # The group is written; the manager must restart to see it. The helper does
    # that when it offers it (#307); else SSH does when there is a login (opened
    # now if it is not yet), else it is the line to run. A login that cannot be
    # had is no step.
    if ops is not None and env.helper_restarts_manager:
        restarted = await _helper_restart_manager(ops, gate)
        if restarted:
            return True, added + "; " + restarted
    # Only where the plan said so: no login, a system unit or root is a line.
    step = None
    if env.manager_restart and not env.control_node:
        step = gate.step or await gate.open(elevate=True)
    return True, added + "; " + await _apply_group(step, facts)


def _stopped(reply: Any) -> str:
    """What a Docker restart stopped, as the helper counted it: a count it could
    not take is unknown, never none."""
    if not reply.managed_running_known:
        return "; how many managed containers it stopped is unknown"
    if reply.managed_running:
        return f"; {reply.managed_running} managed container(s) were stopped by it"
    return ""


async def _helper_restart_manager(ops: Any, gate: _SshGate) -> str:
    """Restart the agent's user manager through the helper: what was queued, or
    ``""`` when it could not be (the helper refused, or is not reachable), so the
    caller falls to SSH or the line. The agent goes down with the manager; the
    re-check waits for it."""
    try:
        reply = await tools.helper.ainvoke(ops, helper_pb2.RestartUserManager())
    except (tools.helper.HelperUnavailable, tools.helper.HelperRefused) as exc:
        logger.info("doctor: the helper did not restart the user manager: %s", exc)
        return ""
    except Exception as exc:  # noqa: BLE001 - the node or its agent went away
        logger.info("doctor: the user manager restart was not sent: %s", exc)
        return ""
    gate.agent_restarting = True
    return (
        f"queued the restart of {reply.unit or 'the user manager'}, so the agent "
        "can run containers once it reconnects"
    )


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
        text, over_ssh = await _finish_caches(
            gate, facts.user, unsent, refused, partial
        )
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


def _cannot_act_as(step: _SshStep, user: str) -> bool:
    """Whether this SSH login could not hand files to ``user``: it is another
    account and has no way to root, so a ``chown`` to them is not its to do."""
    return bool(user) and user != step.caps.user and not _has_sudo_path(step.caps)


async def _finish_caches(
    gate: _SshGate,
    user: str,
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
        owner = user or (step.caps.user if step is not None else "")
        if step is not None and not _cannot_act_as(step, owner):
            action = f"chown -hR {shlex.quote(owner)}:{shlex.quote(owner)} " + " ".join(
                _shell_path(d) for d in unsent
            )
            try:
                result = await step.runner.run(
                    action, why=f"give {', '.join(unsent)} back to {owner}"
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
    pick it up. Reached when the helper cannot restart it: an SSH step when there
    is a login, else a line for a person."""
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


#: ``launchctl``'s answer for a job that is not loaded: load it, do not restart
#: it. Any other failure is the restart's own and is reported as it is.
LAUNCHD_NOT_FOUND = 113


async def _ssh_restart_agent(step: _SshStep, finding: Finding) -> Repair:
    check = finding.check
    if step.caps.is_mac:
        domain = f"user/{step.caps.uid}"
        action = f"launchctl kickstart -k {domain}/{step.paths.unit_name}"
        result = await step.session.run(action, timeout=60)
        if result.returncode == LAUNCHD_NOT_FOUND:
            action = f"launchctl bootstrap {domain} {shlex.quote(step.paths.unit_path)}"
            result = await step.session.run(action, timeout=60)
        return Repair(
            check,
            action,
            result.ok,
            "restarted the agent" if result.ok else result.stderr.strip()[:200],
        )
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


def _snippet_outcome(reply: Any) -> str:
    """What the helper did, and what is still owed: the reboot, which is never
    the doctor's."""
    did = "wrote" if reply.enabled else "removed"
    if not reply.changed:
        did = "found it already " + ("written" if reply.enabled else "removed")
    return (
        f"{did} {reply.path} and ran update-grub; it takes effect at the next "
        "reboot, which the doctor never does"
    )


def _kernel_jobs(
    report: DoctorReport, fixes: Sequence[str], unfixes: Sequence[str]
) -> list[tuple[Finding | None, str, bool]]:
    """The fixes a treat names, each with the finding that anchors it (or
    ``None``, reported as not done): a fix is written for a finding that offers
    it and taken away from one whose fix is written or in effect. Once per fix,
    however many findings carry it."""
    jobs: list[tuple[Finding | None, str, bool]] = []
    for fix, enabled in [(f, True) for f in fixes] + [(f, False) for f in unfixes]:
        wanted = (
            (kernel_checks.OFFERED,)
            if enabled
            else (kernel_checks.PENDING, kernel_checks.APPLIED)
        )
        anchor = next(
            (
                f
                for f in report.findings
                if kernel_checks.fix_of(f)[1] == fix
                and kernel_checks.fix_of(f)[0] in wanted
            ),
            None,
        )
        jobs.append((anchor, fix, enabled))
    return jobs


def _fix_not_offered(fix: str, enabled: bool, report: DoctorReport) -> Repair:
    """A named fix that no finding on this node offers: said without opening a
    login or asking for a password. It names the check that carries the fix on
    this node, so a CMA-signature line is not filed under the release table."""
    verb = "apply" if enabled else "restore"
    check = next(
        (f.check for f in report.findings if kernel_checks.fix_of(f)[1] == fix),
        "kernel-known-issues",
    )
    return Repair(
        check,
        "none",
        False,
        f"not offered: no finding on this node offers to {verb} {fix} "
        "(it is not needed, or it is already "
        + ("written" if enabled else "removed")
        + ")",
    )


async def _carry_out_fix(
    server: ControlPlaneServer,
    node_id: str,
    finding: Finding,
    fix: str,
    enabled: bool,
    env: doctor_repairs.RepairEnv,
    gate: _SshGate,
    report: DoctorReport,
) -> None:
    """One named kernel fix, by the first transport that is available here."""
    row = doctor_repairs.row_named("set-kernel-snippet")
    try:
        await _carry_out(
            server,
            node_id,
            finding,
            row,
            doctor_repairs.select(row, env),
            env,
            gate,
            report,
            choice=(fix, enabled),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - the report is still returned
        logger.warning("doctor: the %s fix failed: %s", fix, exc)
        report.repairs.append(
            Repair(finding.check, "none", False, f"stopped on an error: {exc}")
        )


async def _ssh_set_kernel_snippet(
    step: _SshStep, finding: Finding, fix: str, enabled: bool
) -> Repair:
    """The helper's change by login: the drop-in written (or removed) with its
    fixed text, then ``update-grub``. The drop-in's prior state is read first
    (absent, or its exact bytes) and a failing ``update-grub`` puts that back,
    whichever direction the change went. An undo that cannot run (sudo declined
    or refused, a dropped session) is folded into a ``partial:`` message that
    says what ran. Never a reboot."""
    path = known_issues.SNIPPET_FILES[fix]
    text = known_issues.SNIPPET_FILE_TEXT[fix]
    action = f"write {path}" if enabled else f"remove {path}"
    both = f"{action} && update-grub"
    exists = await step.session.run(f"test -e {path}", timeout=30)
    if exists.returncode not in (0, 1):
        return Repair(
            finding.check,
            action,
            False,
            "the current drop-in could not be read: "
            + (exists.stderr.strip()[:160] or f"exit {exists.returncode}"),
        )
    before: str | None = None
    if exists.ok:
        read = await step.session.run(f"cat {path}", timeout=30)
        if not read.ok:
            return Repair(
                finding.check,
                action,
                False,
                f"the current drop-in could not be read: {read.stderr.strip()[:160]}",
            )
        before = read.stdout
    changed = before != (text if enabled else None)

    async def put_back() -> str:
        """Restore ``before``; ``""`` when done, else why it was not."""
        try:
            if before is None:
                undo = await step.runner.run(
                    f"rm -f {path}", why="put the GRUB drop-in back as it was"
                )
            else:
                undo = await step.runner.run(
                    f"tee {path}",
                    why="put the GRUB drop-in back as it was",
                    stdin=before,
                )
        except SudoDeclined as exc:
            return exc.reason
        except BootstrapError as exc:  # a refused password, a dropped session
            return str(exc)
        return "" if undo.ok else (undo.stderr.strip()[:160] or "the command failed")

    if changed:
        if enabled:
            wrote = await step.runner.run(
                f"tee {path}", why=f"write the {fix} snippet", stdin=text
            )
        else:
            wrote = await step.runner.run(
                f"rm -f {path}", why=f"remove the {fix} snippet"
            )
        if not wrote.ok:
            # The write itself failed: whatever it left is put back too.
            reason = wrote.stderr.strip()[:200]
            failed = await put_back()
            return Repair(
                finding.check,
                action,
                False,
                (
                    reason
                    if not failed
                    else f"partial: {reason}; putting {path} back failed: {failed}"
                ),
            )
    grub = await step.runner.run("update-grub", why="regenerate the GRUB config")
    if grub.ok:
        return Repair(
            finding.check,
            both,
            True,
            f"{'wrote' if enabled else 'removed'} {path} and ran update-grub; "
            "it takes effect at the next reboot, which the doctor never does",
        )
    why = grub.stderr.strip()[:160]
    if not changed:
        return Repair(finding.check, both, False, f"update-grub failed: {why}")
    failed = await put_back()
    if failed:
        return Repair(
            finding.check,
            both,
            False,
            f"partial: update-grub failed: {why}; putting {path} back failed: "
            f"{failed}; ran: [{'wrote' if enabled else 'removed'} {path}]",
        )
    return Repair(
        finding.check,
        both,
        False,
        f"update-grub failed: {why}; {path} was put back as it was",
    )


_NTP_READ_BACK = "timedatectl show -p NTP --value"


async def _ssh_set_time_sync(step: _SshStep, finding: Finding) -> Repair:
    """``timedatectl set-ntp true``, then the switch read back as the helper
    does: ``NTP`` must say ``yes``, or the change did not take."""
    action = "timedatectl set-ntp true"
    result = await step.runner.run(action, why="switch the node's time service on")
    if not result.ok:
        return Repair(finding.check, action, False, result.stderr.strip()[:200])
    read = await step.session.run(_NTP_READ_BACK, timeout=30)
    said = read.stdout.strip().lower()
    if not read.ok:
        return Repair(
            finding.check,
            action,
            False,
            f"partial: reading NTP back failed: "
            f"{read.stderr.strip()[:160] or 'no answer'}; ran: [{action}]",
        )
    if said != "yes":
        return Repair(
            finding.check,
            action,
            False,
            f"partial: timedatectl still reads NTP={said or 'nothing'}; "
            f"ran: [{action}]",
        )
    return Repair(finding.check, action, True, "the node's time service is switched on")


async def _ssh_set_serving_power(step: _SshStep, finding: Finding) -> Repair:
    result = await step.runner.run("pmset -c sleep 0", why="stop this Mac sleeping")
    return Repair(
        finding.check,
        "pmset -c sleep 0",
        result.ok,
        (
            "this Mac no longer sleeps by itself on mains power"
            if result.ok
            else result.stderr.strip()[:200]
        ),
    )


async def _ssh_start_at_boot(step: _SshStep, finding: Finding) -> Repair:
    from spark_pulse.agent.bootstrap import InstallReport, start_at_boot

    action = "spark-pulse-agent install --boot-only"
    install = InstallReport(host="", username=step.caps.user)
    try:
        await start_at_boot(step.session, step.runner, step.caps, step.paths, install)
    except (BootstrapError, bundle.MissingAgentBinary) as exc:
        return Repair(finding.check, action, False, str(exc)[:300])
    return Repair(
        finding.check, action, True, "the agent starts at boot, with nobody logged in"
    )


#: How long the SSH step waits for the persistence daemon to set the mode, as
#: the helper's own wait does.
PERSISTENCE_SETTLE_SECONDS = 8.0
_PERSISTENCE_QUERY = "nvidia-smi --query-gpu=persistence_mode --format=csv,noheader"


async def _persistence_mode(step: _SshStep, timeout: float = 30) -> str:
    """``enabled``, ``disabled``, ``not_reported`` (the driver says N/A) or
    ``unknown`` (the read itself failed or said nothing)."""
    read = await step.session.run(_PERSISTENCE_QUERY, timeout=timeout)
    words = [w.strip().lower() for w in read.stdout.splitlines() if w.strip()]
    if not read.ok or not words:
        return "unknown"
    if "disabled" in words:
        return "disabled"
    return "enabled" if all(w == "enabled" for w in words) else "not_reported"


async def _ssh_enable_gpu_persistence(step: _SshStep, finding: Finding) -> Repair:
    """The helper's choice, by login (#406): the persistence daemon's unit only
    when systemd reports it ``loaded`` (no systemctl, or no unit, is the flag; a
    masked one is reported, never worked around), then the mode read back and
    the flag run as well when the daemon left it off."""
    check = finding.check
    unit = "nvidia-persistenced.service"
    state = await step.session.run(f"systemctl show -p LoadState {unit}", timeout=30)
    if state.returncode == 127 or "command not found" in (state.stderr or ""):
        load = "not-found"  # no systemd here: no unit either
    elif not state.ok:
        # A manager that does not answer about the unit leaves the flag, as it
        # does for the helper: the read-back says whether it held.
        load = "unanswered"
    else:
        load = state.stdout.strip().partition("=")[2] or state.stdout.strip()
    if load == "masked":
        return Repair(
            check,
            f"systemctl show -p LoadState {unit}",
            False,
            f"{unit} is masked on this node, so it was not enabled; unmask it "
            "(systemctl unmask) or run nvidia-smi -pm 1 on that machine",
        )
    flag = "nvidia-smi -pm 1"
    if load != "loaded":
        result = await step.runner.run(flag, why="turn on GPU persistence mode")
        mode = await _persistence_mode(step) if result.ok else "unknown"
        lasts = (
            "systemd did not answer about the unit, so it is not known whether "
            "it survives a reboot"
            if load == "unanswered"
            else "it lasts until the next boot"
        )
        return Repair(
            check,
            flag,
            result.ok and mode == "enabled",
            (
                f"ran {flag} and read persistence mode back as {mode}: {lasts}"
                if result.ok
                else result.stderr.strip()[:200]
            ),
        )
    action = f"systemctl enable --now {unit}"
    result = await step.runner.run(action, why=f"enable {unit}")
    if not result.ok:
        return Repair(check, action, False, result.stderr.strip()[:200])
    # Bounded by the clock, not by a count of sleeps: a query that hangs must
    # not stretch the settle time. `disabled` and `unknown` are both "not yet";
    # `not_reported` is final.
    deadline = time.monotonic() + PERSISTENCE_SETTLE_SECONDS
    mode = await _persistence_mode(step)
    while mode in ("disabled", "unknown") and (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(1.0, left))
        mode = await _persistence_mode(
            step, timeout=max(1.0, min(30.0, deadline - time.monotonic()))
        )
    if mode in ("disabled", "unknown"):
        # Still off, or the read never answered: the flag once; its exit status
        # and the read-back are the real answers.
        ran = await step.runner.run(flag, why="the daemon left persistence mode off")
        action = f"{action} && {flag}"
        if not ran.ok:
            return Repair(
                check,
                action,
                False,
                f"enabled the unit, then {flag} failed: {ran.stderr.strip()[:200]}",
            )
        mode = await _persistence_mode(step)
        return Repair(
            check,
            action,
            mode == "enabled",
            "enabled the unit, but persistence mode was not on, so "
            f"{flag} set it as well (it reads back as {mode})",
        )
    return Repair(
        check,
        action,
        mode == "enabled",
        f"enabled the unit; persistence mode reads back as {mode}",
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
    restart = "systemctl restart docker"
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
    owner = step.agent_user or step.caps.user
    if _cannot_act_as(step, owner):
        return Repair(
            check,
            "none",
            False,
            f"not attempted ({NEEDS_HUMAN}): the agent runs as {owner} and this SSH "
            f"login is {step.caps.user}, which has no way to root to give files "
            f"to them; run sudo chown -hR {owner} on that machine",
            via="human",
        )
    found, error = await _foreign_owned(
        _ssh_probe(step.session), _engine_cache_dirs(), owner
    )
    if error or not found:
        return Repair(
            check,
            "none",
            False,
            error or "nothing foreign-owned is left in the caches",
        )
    user = shlex.quote(owner)
    targets = " ".join(_shell_path(directory) for directory, _ in found)
    action = f"chown -hR {user}:{user} {targets}"
    result = await step.runner.run(
        action, why=f"give the engine caches back to {owner}"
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
            step.session,
            step.runner,
            step.caps,
            step.paths,
            install,
            kinds=finding.dropins or None,
        )
    except (BootstrapError, bundle.MissingAgentBinary) as exc:
        return Repair(
            finding.check, "write the sudoers drop-ins", False, str(exc)[:300]
        )
    # A drop-in this sudo cannot take is said, not failed: the repair wrote the rest.
    failed = [c for c in install.concessions if c.capability != "sudoers-unsupported"]
    if failed:
        return Repair(
            finding.check,
            "write the sudoers drop-ins",
            False,
            "; ".join(c.detail for c in failed)[:300],
        )
    return Repair(
        finding.check,
        "write the sudoers drop-ins",
        True,
        "the sudoers drop-ins are written again",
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
    "set-time-sync": _ssh_set_time_sync,
    "set-serving-power": _ssh_set_serving_power,
    "start-at-boot": _ssh_start_at_boot,
    "set-kernel-snippet": _ssh_set_kernel_snippet,
    "enable-gpu-persistence": _ssh_enable_gpu_persistence,
    "add-docker-group": _ssh_add_docker_group,
    "move-buildkit-database": _ssh_move_buildkit,
    "chown-engine-caches": _ssh_chown_caches,
    "write-agent-sudoers": _ssh_write_sudoers,
    "tighten-identity-key": _ssh_tighten_key,
    "repush-trust-bundle": _ssh_repush_bundle,
}
