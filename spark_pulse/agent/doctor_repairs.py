"""How a repair is carried out: the helper, SSH with sudo, or a line for a human.

One row per repair (:class:`RepairAction`), naming the checks it answers and the
**transports** that can carry it out, in preference order:

``helper``
    A typed request to the node's privileged helper (``helper.proto``), relayed
    by the node's own agent. No SSH login, no sudo password.
``ssh``
    The command the doctor has always run, through ``PrivilegedRunner``. The
    way in when the agent is down (restart its unit, enable lingering) and for
    a node that has no helper.
``human``
    The exact line to run on that machine. Always available.

**The selection is a decision the doctor makes before any click**
(:func:`select`) and reports (:func:`plan_entry`), so the dialog can say what
will happen: the first transport, in the row's order, that is available *here*.

**The disruptive rule.** A repair that interrupts running work or changes who
may drive Docker (``disruptive``, which equals the ``disruptive`` option on the
helper request that carries it; a test holds the two together) rides the helper
only while sign-in (``auth_enabled``) is on. With it off the API answers every
caller, so a helper repair has no human secret in front of it: the sudo
password over SSH is the secret that remains, and without an SSH path the line
stays a decision for a person.

**A policy refusal is final.** When the helper answers ``REFUSED`` (or
``INVALID_ARGUMENT``) the helper owns the policy: the repair is reported and not
retried over SSH.

Pure: this module reads nothing and runs nothing. :mod:`spark_pulse.agent.doctor`
holds the executors, because they need its probes and sessions.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from spark_pulse.agent import helper_pb2, helper_registry, helper_rules, node_tuning
from spark_pulse.agent.doctor_checks.gpu import PERSISTENCE_DISABLED
from spark_pulse.agent.doctor_checks.model import (
    FIXABLE,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    Finding,
)

HELPER = "helper"
SSH = "ssh"
HUMAN = "human"
TRANSPORTS = (HELPER, SSH, HUMAN)

#: The helper unit the doctor's repairs are hosted by.
ACTIONS_UNIT = "ACTIONS"
CACHES_UNIT = "CACHES"


@dataclass(frozen=True)
class RepairFacts:
    """What an argument builder may know: read from the node just before the
    repair, never from the diagnosis, because a directory that came right in
    between is one the repair must not touch."""

    #: The agent's own user (what ``id -un`` says under the agent).
    user: str = ""
    #: The engine cache directories holding files that user does not own.
    foreign_dirs: tuple[str, ...] = ()
    #: Why the node could not be read (a scan that failed, no user): unknown,
    #: which is never the same as clean.
    error: str = ""
    #: The operator decided to restart Docker over whatever it still runs (the
    #: ``force`` of a treat). Never set by the doctor itself.
    force: bool = False
    #: The fix an operator named for a decision (``kho-off``) and which way:
    #: written (``enabled``) or taken away. Set by the treat, never by the
    #: diagnosis.
    choice: str = ""
    enabled: bool = True


@dataclass(frozen=True)
class RepairAction:
    """One repair and every way it can be carried out."""

    id: str
    #: The checks whose findings this repair answers.
    checks: tuple[str, ...]
    #: In preference order; ``human`` is always last and always available.
    transports: tuple[str, ...]
    #: Whether it interrupts running work or changes who may drive Docker.
    #: Equals the ``disruptive`` option of ``helper_action`` where there is one.
    disruptive: bool = False
    #: The helper request message that carries it (``helper.proto``), and the
    #: names of the fields its builder sets.
    helper_action: str = ""
    helper_args: tuple[str, ...] = ()
    #: Builds those fields from what the node says now.
    build: Callable[[RepairFacts], Mapping[str, Any]] | None = None
    #: The repair restarts the agent's own unit: it can never ride the agent
    #: (and so the helper), whatever the helper offers.
    requires_agent_down: bool = False
    #: The SSH step needs root (and so a sudo path, and a password unless the
    #: node has none).
    ssh_privileged: bool = False
    #: What undoes it; empty when nothing does (ownership is not recorded).
    reversible: str = ""
    needs_reboot: bool = False
    #: The check a re-read of which says whether it worked.
    verify: str = ""
    #: The finding this row answers when its check id alone is not enough
    #: (``docker-socket`` is two repairs).
    when: Callable[[Finding], bool] = field(default=lambda finding: True)
    #: The line for a person, given the finding that wants it.
    line: Callable[[Finding], str] = field(default=lambda finding: finding.remedy)
    #: A row that only ever instructs keeps the finding's own verdict: the
    #: reinstall that ``agent-version`` asks for is not something this module
    #: can promise either way.
    keeps_verdict: bool = False
    #: The row answers a ``needs-a-decision`` finding: it is never the generic
    #: repair's, and is carried out only when a treat names the fix. Its plan
    #: and verdict are still true to what can be done here (a line for a
    #: person when no transport can act).
    decision: bool = False
    #: A line that depends on the direction of the change and on whether the
    #: node is the control plane: ``(finding, enabled, control_node)``.
    directed_line: Callable[[Finding, bool, bool], str] | None = None

    def human_line(
        self, finding: Finding, *, enabled: bool = True, control_node: bool = False
    ) -> str:
        """The line for a person, in the direction asked."""
        if self.directed_line is not None:
            return self.directed_line(finding, enabled, control_node)
        return self.line(finding)

    def answers(self, finding: Finding) -> bool:
        return finding.check in self.checks and self.when(finding)


def _dirs(facts: RepairFacts) -> Mapping[str, Any]:
    """The directories to hand to the helper: those it accepts, and the hub
    named exactly beside ``~/.cache/huggingface`` (the models the engine writes
    there are the operator's too; the helper walks the parent around them)."""
    sendable: list[str] = []
    for directory in facts.foreign_dirs:
        if helper_rules.helper_can_chown(directory):
            sendable.append(directory)
            if directory == "~/.cache/huggingface":
                sendable.append("~/.cache/huggingface/hub")
    return {"dirs": sendable}


def _buildkit(finding: Finding) -> bool:
    from spark_pulse.agent.doctor_checks import BUILDKIT_INVALID_DATABASE_REMEDY

    return finding.remedy == BUILDKIT_INVALID_DATABASE_REMEDY


def _time_sync_off(finding: Finding) -> bool:
    from spark_pulse.agent.doctor_checks import TIME_SYNC_REMEDY

    return finding.remedy == TIME_SYNC_REMEDY


def _fix_offered(finding: Finding) -> bool:
    from spark_pulse.agent.doctor_checks.kernel import OFFERED, fix_of

    return fix_of(finding)[0] == OFFERED


def _snippet_arguments(facts: RepairFacts) -> Mapping[str, Any]:
    """The request's fields: the snippet as the helper's enum, and which way."""
    fix = facts.choice or "kho-off"
    return {
        "id": getattr(helper_pb2, "KERNEL_SNIPPET_ID_" + fix.upper().replace("-", "_")),
        "enabled": facts.enabled,
    }


def _snippet_line(
    finding: Finding, enabled: bool = True, control_node: bool = False
) -> str:
    """The lines for a person, for the direction asked: the apply, or the
    removal (a restore that no transport can carry must not print the apply)."""
    from spark_pulse.agent.doctor_checks.kernel import fix_of, human_lines

    fix = fix_of(finding)[1]
    return human_lines(fix, enabled, control_node) if fix else finding.remedy


def _daemon_down(finding: Finding) -> bool:
    from spark_pulse.agent.doctor_checks import DAEMON_DOWN_REMEDY

    return finding.remedy == DAEMON_DOWN_REMEDY


REPAIRS: tuple[RepairAction, ...] = (
    RepairAction(
        id="restart-agent",
        checks=("unit", "agent-connection", "certificate"),
        transports=(SSH, HUMAN),
        requires_agent_down=True,
        verify="agent-connection",
    ),
    RepairAction(
        id="enable-linger",
        checks=("linger",),
        transports=(HELPER, SSH, HUMAN),
        helper_action="EnableLinger",
        helper_args=("user",),
        build=lambda facts: {"user": facts.user},
        ssh_privileged=True,
        reversible="loginctl disable-linger",
        verify="linger",
        line=lambda finding: (
            "sudo " + finding.remedy
            if finding.remedy and not finding.remedy.startswith("sudo ")
            else finding.remedy
        ),
    ),
    RepairAction(
        id="add-docker-group",
        checks=("docker-socket",),
        transports=(HELPER, SSH, HUMAN),
        # It changes who may drive Docker.
        disruptive=True,
        helper_action="AddAgentUserToGroup",
        helper_args=("group",),
        build=lambda facts: {"group": helper_rules.DOCKER_GROUP},
        ssh_privileged=True,
        reversible="gpasswd -d <user> docker",
        verify="docker-socket",
        # Only the case the check found fixable: a daemon that is down for
        # another reason is a person's, whatever the helper offers.
        when=lambda finding: (
            finding.verdict == FIXABLE
            and not _buildkit(finding)
            and not _daemon_down(finding)
        ),
    ),
    RepairAction(
        id="move-buildkit-database",
        checks=("docker-socket",),
        transports=(HELPER, SSH, HUMAN),
        # Restarts the daemon: whatever it runs stops.
        disruptive=True,
        # The helper moves the fixed path aside and restarts Docker (#307); it
        # refuses while it cannot tell that nothing is running, unless forced.
        helper_action="MoveAsideBuildkitDb",
        helper_args=("force",),
        build=lambda facts: {"force": facts.force},
        ssh_privileged=True,
        reversible="mv /var/lib/docker/buildkit.bak-<time> /var/lib/docker/buildkit",
        verify="docker-socket",
        when=_buildkit,
    ),
    RepairAction(
        id="restart-docker",
        checks=("docker-socket",),
        transports=(HELPER, HUMAN),
        # Whatever the daemon runs stops.
        disruptive=True,
        helper_action="RestartDocker",
        helper_args=("force",),
        build=lambda facts: {"force": facts.force},
        verify="docker-socket",
        # A daemon that is down for a reason the doctor does not recognise: the
        # helper restarts it unless it cannot tell nothing is running, which is
        # a decision for a person (`force`).
        when=_daemon_down,
    ),
    RepairAction(
        id="set-time-sync",
        checks=("time-sync",),
        transports=(HELPER, SSH, HUMAN),
        # Switching the node's time service on interrupts nothing.
        helper_action="SetTimeSync",
        helper_args=("enabled",),
        build=lambda facts: {"enabled": True},
        ssh_privileged=True,
        reversible="sudo timedatectl set-ntp false",
        verify="time-sync",
        # Only a node whose time service is off: one that has it on and still
        # cannot reach a source is the network's, and a person's.
        when=_time_sync_off,
    ),
    RepairAction(
        id="set-serving-power",
        checks=("sleep",),
        transports=(HELPER, SSH, HUMAN),
        helper_action="SetServingPower",
        build=lambda facts: {},
        ssh_privileged=True,
        reversible="sudo pmset -c sleep <minutes>, at that Mac: it may sleep at once",
        verify="sleep",
    ),
    RepairAction(
        id="start-at-boot",
        checks=("boot",),
        # Root's part is the agent's own installer, which no helper runs.
        transports=(SSH, HUMAN),
        ssh_privileged=True,
        reversible="sudo rm /Library/LaunchDaemons/com.sparkpulse.agent.boot.plist",
        verify="boot",
    ),
    RepairAction(
        id="set-kernel-snippet",
        checks=("kernel-known-issues", "cma-signature"),
        transports=(HELPER, SSH, HUMAN),
        # A boot-configuration change: through the helper only with sign-in on.
        # It never reboots; the node keeps its command line until a person does.
        disruptive=True,
        needs_reboot=True,
        decision=True,
        helper_action="SetKernelCmdlineSnippet",
        helper_args=("id", "enabled"),
        build=_snippet_arguments,
        ssh_privileged=True,
        reversible="the same action with enabled false, then a reboot",
        verify="kernel-known-issues",
        # Only a finding that offers a fix: one whose fix is written and waits
        # for a reboot, or is in effect, has nothing left to decide.
        when=_fix_offered,
        line=_snippet_line,
        directed_line=_snippet_line,
    ),
    RepairAction(
        id="chown-engine-caches",
        checks=("engine-cache-ownership",),
        transports=(HELPER, SSH, HUMAN),
        helper_action="ChownEngineCaches",
        helper_args=("dirs",),
        build=_dirs,
        ssh_privileged=True,
        verify="engine-cache-ownership",
    ),
    RepairAction(
        id="enable-gpu-persistence",
        checks=("gpu-persistence",),
        transports=(HELPER, SSH, HUMAN),
        # No argument: the helper prefers nvidia-persistenced.service where the
        # node has the unit (it survives a reboot) and runs `nvidia-smi -pm 1`
        # where it does not (#406). Nothing running is interrupted.
        helper_action="SetGpuPersistence",
        build=lambda facts: {},
        ssh_privileged=True,
        reversible="sudo nvidia-smi -pm 0, or systemctl disable --now "
        "nvidia-persistenced.service",
        verify="gpu-persistence",
        # Only a reading of "disabled": a driver that does not report
        # persistence mode (a GB10's N/A) is unknown, and offered nothing.
        when=lambda finding: finding.reading == PERSISTENCE_DISABLED,
    ),
    RepairAction(
        id="write-agent-sudoers",
        checks=("agent-privilege",),
        transports=(SSH, HUMAN),
        ssh_privileged=True,
        reversible="remove /etc/sudoers.d/spark-pulse-agent-{nmcli,memory,tuning}",
        verify="agent-privilege",
        # Rewriting the drop-ins cannot unblock sudo itself.
        when=lambda finding: bool(finding.dropins)
        and not finding.detail.startswith("sudo is blocked"),
        # The control node's is the agent's `install --sudoers-only` by full
        # path; a peer's is the install, which writes the drop-ins with the rest
        # of the agent.
        line=lambda finding: (
            finding.remedy.split(": ", 1)[1]
            if "--sudoers-only" in finding.remedy
            else "reinstall the agent from the Cluster page: open this node and "
            "choose Install agent"
        ),
    ),
    RepairAction(
        id="tighten-identity-key",
        checks=("identity-permissions",),
        transports=(SSH, HUMAN),
        requires_agent_down=False,
        reversible="chmod <previous mode> node.key",
        verify="identity-permissions",
    ),
    RepairAction(
        id="repush-trust-bundle",
        checks=("trust-bundle-file",),
        transports=(SSH, HUMAN),
        verify="trust-bundle-file",
    ),
    RepairAction(
        id="reinstall-agent",
        checks=("agent-version",),
        transports=(HUMAN,),
        keeps_verdict=True,
        verify="agent-version",
    ),
)


def _tuning_checks(consequential: bool) -> tuple[str, ...]:
    return tuple(
        node_tuning.check_name(t.id)
        for t in node_tuning.TUNINGS
        if t.consequential == consequential and not t.advisory
    )


#: The node clean-ups (#308), one row per helper request class. They are not in
#: :data:`REPAIRS`: a clean-up is never the generic repair's, it is changed only
#: when a treat names it in ``apply``/``restore`` (:func:`tuning_row`). A row's
#: ``disruptive`` is its class's: the same as the ``consequential`` flag of every
#: tuning it carries, and as the ``disruptive`` option of its helper request.
TUNING_ROWS: tuple[RepairAction, ...] = (
    RepairAction(
        id="set-tuning",
        checks=_tuning_checks(False),
        transports=(HELPER, SSH, HUMAN),
        helper_action="SetTuning",
        helper_args=("id", "direction"),
        ssh_privileged=True,
        reversible="the same action with direction restore",
    ),
    RepairAction(
        id="set-consequential-tuning",
        checks=_tuning_checks(True),
        transports=(HELPER, SSH, HUMAN),
        # What a person at the machine sees or loses.
        disruptive=True,
        helper_action="SetConsequentialTuning",
        helper_args=("id", "direction"),
        ssh_privileged=True,
        reversible="the same action with direction restore",
    ),
)


def tuning_row(tuning: node_tuning.Tuning) -> RepairAction | None:
    """The row that carries a tuning out through the helper, or ``None`` for an
    advisory one (``splash``: no treat, no helper action)."""
    if tuning.advisory:
        return None
    return TUNING_ROWS[1] if tuning.consequential else TUNING_ROWS[0]


def tuning_helper_blocked(finding: Finding, env: "RepairEnv") -> str:
    """Why a tuning finding is not carried out by the helper, or ``""`` when it
    is. The consequential class rides it only while sign-in is on."""
    tuning = node_tuning.tuning_for(str((finding.tuning or {}).get("id", "")))
    row = tuning_row(tuning) if tuning is not None else None
    if row is None:
        return "this clean-up has no helper action"
    return helper_blocked(row, env)


def settle_tuning(finding: Finding, env: "RepairEnv") -> Finding:
    """A clean-up the helper can carry out is ``fixable-here`` whether or not
    there is an SSH login, and says so (``can_treat``). Anything else is left
    exactly as it was read: the SSH path judged it already (a login with a way
    to root), and an absent, applied, unread or advisory clean-up has nothing
    to change."""
    info = finding.tuning
    if not info or finding.status != "warn" or not info.get("id"):
        return finding
    tuning = node_tuning.tuning_for(str(info["id"]))
    if tuning is None or tuning.advisory or tuning_helper_blocked(finding, env):
        return finding
    return replace(
        finding,
        tuning={**info, "can_treat": True},
        verdict=(
            FIXABLE if finding.verdict in (FIXABLE, NEEDS_HUMAN) else finding.verdict
        ),
    )


def tuning_plan_entry(finding: Finding, env: "RepairEnv") -> dict[str, Any] | None:
    """What would happen if a still-costing clean-up were named, when the helper
    carries it: the helper first, and the SSH login (with a password unless the
    node has none) it falls back to when the helper cannot. With no login to
    fall back to, ``needs_ssh`` and ``fallback`` say a line is all that is left.
    ``None`` for a clean-up the helper does not carry (the SSH path judged it
    already, and it has never been in the plan)."""
    info = finding.tuning
    if not info or finding.status != "warn" or tuning_helper_blocked(finding, env):
        return None
    tuning = node_tuning.tuning_for(str(info.get("id", "")))
    row = tuning_row(tuning) if tuning is not None else None
    if row is None:
        return None
    can_fall_back = env.ssh and env.sudo
    return {
        "check": finding.check,
        "repair": row.id,
        "transport": HELPER,
        "needs_ssh": False,
        "needs_password": False,
        "fallback": SSH if can_fall_back else HUMAN,
        "fallback_needs_ssh": True,
        "fallback_needs_password": bool(can_fall_back and not env.passwordless),
        "disruptive": row.disruptive,
        "reversible": row.reversible,
        "needs_reboot": False,
        "line": "",
    }


def row_for(finding: Finding) -> RepairAction | None:
    """The repair that answers a finding, if one is defined."""
    return next((row for row in REPAIRS if row.answers(finding)), None)


def row_named(row_id: str) -> RepairAction:
    return next(row for row in REPAIRS if row.id == row_id)


@dataclass(frozen=True)
class RepairEnv:
    """What a transport is available on, for one node, read once."""

    #: The helper's ``actions`` unit is running and offers these capabilities.
    helper_running: bool = False
    #: Which of the helper's units answer (``SERVE``, ``ACTIONS``, ``CACHES``);
    #: ``None`` says every unit does, which is what ``helper_running`` alone
    #: means. A row is offered only by the unit that hosts its action.
    helper_units_running: frozenset[str] | None = None
    helper_capabilities: frozenset[str] = frozenset()
    helper_unavailable: frozenset[str] = frozenset()
    #: Sign-in is on: a disruptive helper repair has a human in front of it.
    auth_enabled: bool = False
    #: An SSH login was offered and worked, and whether it can reach root.
    ssh: bool = False
    sudo: bool = False
    #: The sudo password is not asked (passwordless, or the login is root).
    passwordless: bool = False
    control_node: bool = False
    #: The login can restart the agent's user manager, which a group the helper
    #: wrote needs before it is seen: the agent runs as a user unit and that
    #: user is not root. One condition for the plan and for the repair.
    manager_restart: bool = False

    def offers(self, row: RepairAction) -> bool:
        """Whether the helper offers this row's action here."""
        return self.offers_action(row.helper_action)

    def offers_action(self, name: str) -> bool:
        """Whether the helper offers the action ``name`` here."""
        decl = _declaration(name)
        hosted = decl is not None and (
            self.helper_units_running is None or decl.unit in self.helper_units_running
        )
        return (
            self.helper_running
            and hosted
            and decl is not None
            and decl.capability in self.helper_capabilities
            and decl.capability not in self.helper_unavailable
        )

    @property
    def helper_restarts_manager(self) -> bool:
        """The user manager a new group needs restarted is restarted by the
        helper (#307): the agent is a user unit of a non-root user (the same
        ``manager_restart`` the SSH step needs, so a system-unit agent keeps its
        line), the helper offers it, and the restart is disruptive, so sign-in
        has to be on. Never on the control node: its user manager hosts the
        control plane, so restarting it ends the repair and the process that
        asked for it; that is a line for a person."""
        return (
            self.manager_restart
            and not self.control_node
            and self.auth_enabled
            and self.offers_action("RestartUserManager")
        )


def _declaration(name: str) -> Any:
    return next((a for a in helper_registry.actions() if a.name == name), None)


def helper_blocked(row: RepairAction, env: RepairEnv) -> str:
    """Why the helper is not a transport for this row, or ``""`` when it is."""
    if not row.helper_action or HELPER not in row.transports:
        return "this repair has no helper action"
    if row.requires_agent_down:
        return "this repair restarts the agent the helper is reached through"
    if not env.offers(row):
        return "the node's helper does not offer it"
    if row.disruptive and not env.auth_enabled:
        return (
            "it is disruptive and sign-in is off, so no one has been asked: "
            "it stays a decision for a person"
        )
    return ""


def ssh_blocked(row: RepairAction, env: RepairEnv) -> str:
    if SSH not in row.transports:
        return "this repair has no SSH step"
    if not env.ssh:
        return "no SSH login to this node is available"
    if row.ssh_privileged and not env.sudo:
        return "the SSH user has no sudo path to root"
    return ""


def available(transport: str, row: RepairAction, env: RepairEnv) -> bool:
    if transport == HELPER:
        return not helper_blocked(row, env)
    if transport == SSH:
        return not ssh_blocked(row, env)
    return transport == HUMAN


def select(row: RepairAction, env: RepairEnv) -> str:
    """The first transport, in the row's order, that is available here."""
    for transport in row.transports:
        if available(transport, row, env):
            return transport
    return HUMAN


def after(transport: str, row: RepairAction, env: RepairEnv) -> str:
    """The transport to try when ``transport`` turned out not to be usable
    after all (the helper said it is unavailable, the SSH login dropped)."""
    seen = False
    for candidate in row.transports:
        if candidate == transport:
            seen = True
        elif seen and available(candidate, row, env):
            return candidate
    return HUMAN


def settle(finding: Finding, env: RepairEnv) -> Finding:
    """The finding with its verdict made true to what can be done here.

    ``fixable-here`` when some available transport can act on this node, else
    ``needs-a-human-on-that-machine`` with the line. A finding that was a
    decision, or has no row, is left as it is.
    """
    row = row_for(finding)
    if (
        row is not None
        and row.decision
        and finding.status in ("warn", "broken")
        and finding.verdict == NEEDS_DECISION
    ):
        # A decision stays one while some transport can carry it out; when none
        # can, it is the exact lines for a person.
        if select(row, env) == HUMAN:
            line = row.human_line(finding, control_node=env.control_node)
            # Appended, not substituted: the finding's own remedy carries the
            # alternative (a kernel rollback) and its source.
            remedy = (
                f"{finding.remedy}\n{line}"
                if line and finding.remedy and line not in finding.remedy
                else line or finding.remedy
            )
            return replace(finding, verdict=NEEDS_HUMAN, remedy=remedy)
        return finding
    if (
        row is None
        or row.keeps_verdict
        or finding.status not in ("warn", "broken")
        or finding.verdict not in (FIXABLE, NEEDS_HUMAN)
    ):
        return finding
    transport = select(row, env)
    if transport == HUMAN:
        return replace(
            finding, verdict=NEEDS_HUMAN, remedy=row.line(finding) or finding.remedy
        )
    if finding.verdict == FIXABLE:
        return finding
    return replace(finding, verdict=FIXABLE)


def plan_entry(finding: Finding, env: RepairEnv) -> dict[str, Any] | None:
    """What would happen for one finding, before anything is clicked."""
    row = row_for(finding)
    if row is None or finding.status not in ("warn", "broken"):
        return None
    if finding.verdict not in (FIXABLE, NEEDS_HUMAN) and not (
        row.decision and finding.verdict == NEEDS_DECISION
    ):
        return None
    transport = select(row, env)
    # The helper writes the group, but the user manager must restart before it
    # is seen, which is an SSH step with sudo when there is a login: the plan
    # says so, so no password is asked that it did not announce.
    follow_up = (
        row.id == "add-docker-group"
        and transport == HELPER
        and env.manager_restart
        and not env.control_node
        and not env.helper_restarts_manager
    )
    entry: dict[str, Any] = {
        "check": finding.check,
        "repair": row.id,
        "transport": transport,
        "needs_ssh": transport == SSH or follow_up,
        "needs_password": (transport == SSH and row.ssh_privileged or follow_up)
        and not env.passwordless,
        "disruptive": row.disruptive,
        "reversible": row.reversible,
        "needs_reboot": row.needs_reboot,
        "line": (
            row.human_line(finding, control_node=env.control_node)
            if transport == HUMAN
            else ""
        ),
    }
    if transport != HELPER and row.helper_action and HELPER in row.transports:
        entry["helper_unavailable"] = helper_blocked(row, env)
    return entry
