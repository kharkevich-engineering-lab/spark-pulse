"""Updating a node's agent over its own stream, and keeping them current.

The agent is updated the way every other node operation happens: the control
plane sends it a command — here the bundle it would otherwise have shipped over
SSH — and the agent installs it and restarts itself. SSH is left for the first
bootstrap only; a node that already runs an agent never needs it again to move
to a new version.

Two entry points:

* :func:`update_node` pushes the current bundle to one connected node and
  reports what came back. The Update action on the Cluster page calls it.
* :func:`start_updater` / :func:`stop_updater` run a background thread that,
  when ``agent_auto_update`` is on, pushes the bundle to any connected peer
  whose running binary is not the one this control plane ships — decided by
  the binary's digest, which cannot lie the way a version string can.

The control node's *agent* is never a target: it runs as a child of the
control-plane process, not from a unit, so it moves to a new version when its
package does, not over the stream. Its *helper* is updated like a peer's: the
agent stages the one its package ships (#619), and nothing is pushed.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from collections.abc import Callable
from typing import Any
from spark_pulse.tools import leadership
from spark_pulse.logging_setup import warn_once
from spark_pulse.agent.errors import STAGE_BEING_CHECKED

logger = logging.getLogger(__name__)

__all__ = [
    "helper_after_update",
    "helper_update_state",
    "agent_updating",
    "helper_updating",
    "start_updater",
    "note_bundle_pushed",
    "stale_peers",
    "stop_updater",
    "sweep_once",
    "update_helper",
    "update_node",
]

#: How often the background updater looks for stale agents.
CHECK_INTERVAL_SECONDS = 300.0
#: And how often while the control plane is fresh from a start. An upgrade is
#: a start: the peers are behind from that moment, and the chain (agent, then
#: its helper) should follow at once, not a sweep and then another later. The
#: first pass comes this soon, when the peers have dialled back in.
SETTLE_INTERVAL_SECONDS = 15.0
#: How long after a start the sweep keeps that pace: enough for every agent to
#: restart on the new build and every helper to follow, with room.
SETTLE_WINDOW_SECONDS = 600.0
#: How long after a push a node reads as updating while it has not yet
#: reported the new build: its restart and its dial back.
UPDATING_SECONDS = 120.0

_thread: threading.Thread | None = None
_stop = threading.Event()


def _is_unknown_op(exc: Any) -> bool:
    """Whether ``exc`` is the agent saying it did not recognise ``install_bundle``.

    Strict, because the answer is "reinstall this agent over SSH": the typed
    ``UnknownOp``, or an older agent's ``ValueError`` carrying exactly the words
    ``command carries no op``. Other errors that merely mention them are not it.
    An agent too old to know the field sees the oneof as empty, which is how a
    pre-self-update agent says it cannot be updated over its stream."""
    from spark_pulse.agent.errors import NO_OP_TEXT, UNKNOWN_OP

    kind = getattr(exc, "error_type", "")
    return kind == UNKNOWN_OP or (
        kind == "ValueError" and getattr(exc, "error_message", "") == NO_OP_TEXT
    )


def _rolled_back_for(node: Any) -> str:
    """:func:`rolled_back_reason` for the node's connected agent."""
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    connection = current.hub.get(node.id) if current is not None else None
    return rolled_back_reason(connection.facts) if connection is not None else ""


def _bundle_for(target: str):
    from spark_pulse.agent.bundle import build_bundle
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    cache = current.server.directory / "bundles" if current is not None else None
    return build_bundle(target=target, cache_dir=cache)


def _platform(node: Any) -> str:
    """The OCI platform ``node``'s agent reports, or empty when unknown."""
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    connection = current.hub.get(node.id) if current is not None else None
    if connection is None:
        return ""
    return str(getattr(connection.facts, "platform", "") or "")


#: The `CommandFailure.type` an agent answers an install of a build it rolled
#: back from (`ROLLED_BACK` in `agent/src/executor/selfupdate.rs`, held to it by
#: `tests/test_agent_text_contract.py`).
ROLLED_BACK = "UpdateRolledBack"


def rolled_back_reason(facts: Any) -> str:
    """Why this node is not pushed the release this control plane ships, or
    empty: its agent came up on that build, did not come up cleanly, and went
    back to the version before it. Decided by the digest the agent reports
    against the one packaged for its platform, so a different build, shipped
    later, is tried again; an explicit update tries this one again too."""
    from spark_pulse.agent.bundle import packaged_digests

    failed = str(getattr(facts, "rolled_back_sha256", "") or "")
    # A digest this control plane does not ship is a build that has been
    # replaced: the release now shipped is a different one, and is tried.
    if not failed or failed not in set(packaged_digests().values()):
        return ""
    version = str(getattr(facts, "rolled_back_version", "") or "") or failed[:12]
    return (
        f"needs a look: agent {version} was rolled back on this node; it is "
        "not pushed again until a different build ships or it is updated "
        "explicitly"
    )


def update_node(node: Any, retry_failed: bool = False) -> dict[str, Any]:
    """Push this control plane's agent bundle to ``node`` over its stream.

    A build the node's agent rolled back from is not pushed again unless
    ``retry_failed`` (an operator's explicit update) says so.

    Returns a report dict. Raises nothing for an expected failure — an
    unreachable node or a refusing agent is recorded in the report — so a
    caller iterating nodes is never stopped by one.
    """
    from spark_pulse.agent.bundle import (
        ALL_TARGETS,
        DEFAULT_TARGET,
        MissingAgentBinary,
        target_for_platform,
    )
    from spark_pulse.agent.errors import NodeOperationError
    from spark_pulse.tools import node_service

    base = {"node_id": node.id, "name": node.name or node.address, "updated": False}
    if node.is_control_plane:
        base["detail"] = (
            "the control node runs its agent from the control-plane process; it "
            "updates when the package does, not over the stream"
        )
        return base
    platform = _platform(node)
    target = target_for_platform(platform)
    if not target:
        # An agent that does not report its platform is older than #172, and
        # every agent that old runs on a Spark: the only target there was.
        target = DEFAULT_TARGET if not platform else ""
    if not target:
        base["detail"] = (
            f"this node is {platform}, and spark-pulse ships an agent only for "
            f"{', '.join(sorted(ALL_TARGETS))}"
        )
        return base
    if not retry_failed:
        held = _rolled_back_for(node)
        if held:
            base["rolled_back"] = True
            base["detail"] = held
            return base
    try:
        bundle = _bundle_for(target)
    except MissingAgentBinary as exc:
        base["detail"] = str(exc)
        return base
    try:
        target = node_service.node_for(node.address, ssh_user=node.ssh_user)
        service = node_service.service_for(target)
        # Only an explicit retry carries the flag, so an agent older than it,
        # and a service that does not know it, are sent exactly what they were.
        extra = {"retry_failed": True} if retry_failed else {}
        result = service.install_bundle(
            bundle.data, bundle.name, bundle.version, **extra
        )
    except node_service.NoAgent as exc:
        base["detail"] = str(exc)
        return base
    except NodeOperationError as exc:
        # An agent older than the self-update op cannot receive it: it does not
        # know the `install_bundle` field, so the whole `op` reads as unset and
        # it answers "command carries no op". Self-update is chicken-and-egg —
        # the very capability to accept the update is what is missing — so this
        # first hop has to go over SSH. `needs_reinstall` tells the caller to
        # reinstall over the control-plane key already in the node's
        # `authorized_keys`, which is bootstrap-class work and the one place SSH
        # still belongs.
        if getattr(exc, "error_type", "") == ROLLED_BACK:
            base["rolled_back"] = True
            base["detail"] = (
                "needs a look: this agent rolled back from the build it was "
                f"sent and does not install it again ({exc.error_message})"
            )
            return base
        if _is_unknown_op(exc):
            base["needs_reinstall"] = True
            base["detail"] = (
                "this agent predates stream self-update, so it cannot update "
                "itself; reinstall it over SSH to bring it current"
            )
            return base
        base["detail"] = str(exc)
        return base
    except Exception as exc:  # the agent ran it and it failed — reachable
        base["detail"] = str(exc)
        return base
    helper_error = getattr(bundle, "helper_error", "")
    helper_note = ""
    if helper_error:
        # The agent updated; `build_bundle` left the helper out and said why.
        # The reason is the helper's state until a release verifies, recorded
        # only now that the push has succeeded.
        helper_note = f"; the bundle ships without the helper: {helper_error}"
        base["helper_error"] = f"the bundle ships without the helper: {helper_error}"
        plan = _packaged_helper(node)
        with _lock:
            _helper_state[node.id] = f"unavailable: {base['helper_error']}"
            if not isinstance(plan, str):
                _helper_final[plan[2]] = base["helper_error"]
    with _lock:
        _pushed_at[node.id] = _now()
        _push_failed.discard(node.id)
    return {
        **base,
        "updated": True,
        "version": result.version,
        "path": result.path,
        "restarting": result.restarting,
        "detail": "staged and restarting onto the new binary" + helper_note,
    }


#: ``(node id, packaged helper digest, packaged agent digest, digest of the
#: helper's .sig and .cert)``: one release, as one node sees it.
Key = tuple[str, str, str, str]

#: One lock around every write of the helper state below: the sweep thread,
#: the update route and the node listing all touch it.
_lock = threading.RLock()

#: The last verdict on each node's helper, by node id: ``current``,
#: ``pending`` or ``unavailable: <reason>`` (``/api/nodes`` reports it).
_helper_state: dict[str, str] = {}

#: Why a release's helper is not pushed, reported (logged) once per control
#: plane run per reason.
_reported_unavailable: set[str] = set()

#: ``(node id, packaged helper digest, packaged agent digest)`` the agent
#: bundle was already pushed for: one release, one node. The bundle is pushed at most once per pair: a stage that is
#: still wrong afterwards is reported, not pushed again.
_restaged: set[Key] = set()

#: Keys whose helper was last read as ``current``: a later push for the same
#: release leaves that reading alone.
_current_for: set[Key] = set()

#: Keys the bundle was pushed a further time for: an agent already on the
#: new build whose stage is still empty (its own startup staging cannot have
#: run), one more push, once.
_repushed: set[Key] = set()

#: Seconds between reads while the pass waits (the agent coming back, its
#: stage being checked).
POLL_SECONDS = 1.0

#: How long the pass waits for a stage the agent is still checking.
STAGE_CHECK_WAIT_SECONDS = 60.0

#: How long to wait, after a successful ``UpdateHelper``, for the units to
#: restart onto the new build before reading them again.
RESTART_WAIT_SECONDS = 20.0

#: How long ``POST /api/nodes/{id}/update`` waits for the agent to come back on
#: the pushed bundle before reading the helper (bounded; a timeout leaves the
#: recorded state, it never guesses).
RECONNECT_WAIT_SECONDS = 60.0

#: The same key -> a reason that retrying cannot fix
#: (a protocol change needs a reinstall); not asked again for that digest.
_helper_final: dict[Key, str] = {}

#: Failure kinds that name a verdict on the staged bytes or the request: the
#: same input is refused the same way again, so every one of them (each named
#: trust reason, unsupported, malformed stage metadata, ...) is final for the
#: release unless it is listed as transient below. A `FAILED` (an I/O error
#: while installing) is retried.
FINAL_KINDS = ("REFUSED", "UNSUPPORTED", "INVALID_ARGUMENT")

#: The known-transient refusals: the agent may still be writing the stage, or
#: the operator may fix the node. Retried (the state directory with a back-off).
TRANSIENT_REFUSALS = (
    "nothing staged",
    "staged file unreadable",
    "untrusted state directory",
)

#: A refusal the node's operator can fix on the node (a state directory with
#: the wrong owner or mode): retried at most this often per release.
BACKOFF_SECONDS = 3600.0
BACKOFF_REFUSALS = ("untrusted state directory",)
_backoff: dict[Key, float] = {}


def _now() -> float:
    return time.monotonic()


#: When the agent bundle was last pushed to each node, by this process.
_pushed_at: dict[str, float] = {}
#: Nodes the sweep's last push did not reach or was refused by.
_push_failed: set[str] = set()
#: When the sweeper started, which is when the control plane did.
_started_at = 0.0


def agent_updating(node_id: str, current: bool | None, rolled_back: str = "") -> bool:
    """Whether ``node_id``'s agent is on its way to the shipped build.

    Either the bundle was just pushed and the agent has not come back on it
    yet (it restarts, so for a moment there is nobody to ask), or it is
    behind and the sweep is about to push for the first time: connected,
    auto-update on, and not held by a release it already rolled back from. A
    push that failed, or that the agent did not come back from in time, is an
    outdated agent and not an updating one: somebody has to look. ``current``
    is the listing's own verdict, ``None`` with no connection.
    """
    if current is True:
        return False
    with _lock:
        pushed = _pushed_at.get(node_id)
        failed = node_id in _push_failed
    if pushed is not None:
        return _now() - pushed < UPDATING_SECONDS
    return current is False and not (rolled_back or failed) and _auto_update_on()


def helper_updating(node_id: str, state: str | None) -> bool:
    """Whether a helper that reads ``pending`` is being brought along: its pass
    is running, or the sweep will come to it. With auto-update off nobody does."""
    if state != "pending":
        return False
    with _lock:
        running = node_id in _passes_running
    return running or _auto_update_on()


def _just_pushed(node_id: str) -> bool:
    """Whether the bundle went to ``node_id`` less than a normal interval ago.

    An agent that took it and still reports the old build (it could not restart
    itself, say) is not sent it again at the pace of a fresh start."""
    with _lock:
        pushed = _pushed_at.get(node_id)
    return pushed is not None and _now() - pushed < CHECK_INTERVAL_SECONDS


_PROTOCOL = re.compile(r"protocol (\d+), this one (\d+)")


def helper_update_state(node_id: str) -> str | None:
    """What the last look at ``node_id``'s helper found, or ``None``."""
    return _helper_state.get(node_id)


def _helper_unavailable(
    node: Any, reason: str, *, log_once: str = ""
) -> dict[str, Any]:
    with _lock:
        _helper_state[node.id] = f"unavailable: {reason}"
    if log_once and log_once not in _reported_unavailable:
        _reported_unavailable.add(log_once)
        logger.warning("helper update unavailable: %s", reason)
    return {"node_id": node.id, "state": _helper_state[node.id], "pushed": False}


def _pending(node: Any, **extra: Any) -> dict[str, Any]:
    with _lock:
        _helper_state[node.id] = "pending"
    return {"node_id": node.id, "state": "pending", "pushed": False, **extra}


def _packaged_helper(node: Any) -> tuple[str, str, Key] | str:
    """``(agent target, packaged helper digest, key)`` for ``node``, or the
    reason there is none. The key names this release for this node: the helper
    and agent digests this control plane ships (not what the node runs now, so
    the marker survives the agent restart the push causes)."""
    from spark_pulse.agent import bundle as agent_bundle

    platform = _platform(node)
    agent_target = agent_bundle.target_for_platform(platform) or (
        agent_bundle.DEFAULT_TARGET if not platform else ""
    )
    helper_target = (
        agent_bundle.helper_target_for_agent_target(agent_target)
        if agent_target
        else ""
    )
    if not helper_target:
        return "no helper is shipped for this platform"
    packaged = agent_bundle.helper_digests().get(helper_target, "")
    if not packaged:
        return "this release ships no helper"
    agent_digest = agent_bundle.packaged_digests().get(agent_target, "")
    signed = agent_bundle.helper_signatures(agent_target)
    sigs = hashlib.sha256(b"".join(signed)).hexdigest()[:16] if signed else ""
    return agent_target, packaged, (node.id, packaged, agent_digest, sigs)


#: What a node's helper reports as ``update_mode`` when it accepts an update
#: with no signature (#356: root's ``allow_unsigned_updates`` is on and no
#: trust root is compiled in).
UNSIGNED = "unsigned"


def _unsigned_reason(mode: str) -> str:
    """Why an unsigned release is not pushed to a node reporting ``mode``."""
    if mode == "unavailable":
        return "unsigned release; allow_unsigned_updates is off on the node"
    return "unsigned release"


def _heartbeat_mode(node: Any) -> str:
    """The ``update_mode`` the node's last heartbeat carried for its actions
    unit, or ``""`` (no heartbeat, a helper that predates the field)."""
    facts = _facts(node)
    for unit in list(getattr(facts, "helper_units", []) or []) if facts else []:
        if _unit_name(unit) == "ACTIONS":
            return str(getattr(unit, "update_mode", "") or "")
    return ""


def _control_without_helper(node: Any) -> bool:
    """Whether ``node`` is a control node whose last heartbeat says no helper was
    ever installed: a choice, not a failure, so it has no update state (#619)."""
    from spark_pulse.agent import agent_pb2 as pb

    if not node.is_control_plane:
        return False
    facts = _facts(node)
    return any(
        _unit_name(unit) == "ACTIONS" and unit.state == pb.UnitStatus.State.ABSENT
        for unit in (list(getattr(facts, "helper_units", []) or []) if facts else [])
    )


def _update_mode(node: Any) -> tuple[str, str]:
    """``(mode, error)``: the ``update_mode`` ``node``'s actions unit reports
    (``signed``, ``unsigned``, ``unavailable``), from its last heartbeat and,
    only when that lacks the field, from a live read; ``""`` when neither says
    (a helper that predates the field, a unit that is not running). ``error``
    is set when the live read failed, which is not the same as the helper
    saying nothing."""
    from spark_pulse import tools

    mode = _heartbeat_mode(node)
    if mode:
        return mode, ""
    try:
        return (
            str(
                getattr(tools.helper.status(node).unit("ACTIONS"), "update_mode", "")
                or ""
            ),
            "",
        )
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _forget(key: Key) -> None:
    with _lock:
        _backoff.pop(key, None)
        _helper_final.pop(key, None)
    with _lock:
        _restaged.discard(key)


def _cannot_restage(reason: str) -> bool:
    """Whether pushing the agent bundle again cannot fix what the agent says is
    wrong: the stage directory is missing or not writable by the agent."""
    return "does not exist" in reason or "not writable" in reason


def _units_verdict(
    node: Any, packaged: str, *, after_update: bool = False
) -> str | None:
    """``current`` only when **every** unit in the helper registry runs the packaged helper; an
    ``unavailable: …`` string when they cannot be brought to it by an update
    (a unit that is not running, or one still on another build); ``None`` when
    the actions unit is stale, which an update fixes. A stale ``serve`` unit
    is fixed by an update too (the helper finishes its own restart), so it is
    reported as a manual step only once ``after_update`` says one has run."""
    from spark_pulse import tools

    return _verdict_of(tools.helper.status(node), packaged, after_update=after_update)


def _behind(report: Any, packaged: str) -> list[str]:
    """The units (registry names; ``actions`` is judged on its own, an update is
    what fixes it) running a build other than ``packaged``. The one comparison
    behind both the verdict and the listing's ``helper_units_behind``."""
    from spark_pulse.agent import helper_registry as registry

    behind = []
    for name in report.names():
        if name == registry.ACTIONS:
            continue
        unit = report.unit(name)
        if unit.state == "RUNNING" and unit.binary_sha256 != packaged:
            behind.append(name)
    return behind


def _verdict_of(
    report: Any, packaged: str, *, after_update: bool = False
) -> str | None:
    """Read every unit in the helper registry. ``actions`` first: it is the
    unit that installs, so while it is stale an update is what fixes things."""
    from spark_pulse.agent import helper_registry as registry

    actions = report.unit(registry.ACTIONS)
    if actions.state != "RUNNING":
        return f"unavailable: the actions unit is {actions.state}: {actions.detail}".rstrip(
            ": "
        )
    if actions.binary_sha256 != packaged:
        for capability, reason in getattr(actions, "unavailable", ()):
            if capability == "action.update_helper" and "no trust roots" in reason:
                return "unavailable: unsigned release"
        return None
    # The units the node reported: a Mac runs `actions` alone (#532).
    for name in report.names():
        if name == registry.ACTIONS:
            continue
        unit = report.unit(name)
        if unit.state != "RUNNING":
            return (
                f"unavailable: the {name.lower()} unit is {unit.state}: "
                f"{unit.detail}"
            ).rstrip(": ")
    behind = _behind(report, packaged)
    if not behind:
        return "current"
    if not after_update:
        return None
    return (
        f"unavailable: the {behind[0].lower()} unit still runs the previous helper; "
        f"restart {registry.SERVICES[behind[0]]}.service"
    )


def _unit_name(unit: Any) -> str:
    from spark_pulse.agent import helper_pb2

    return str(helper_pb2.Unit.Name(unit.unit))


class _HeartbeatUnits:
    """The two units as the node's last heartbeat carried them (`helper_units`),
    shaped like a ``tools.helper.status`` report for :func:`_verdict_of`."""

    def __init__(self, units: Any) -> None:
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import helper_pb2

        self._by_name = {
            helper_pb2.Unit.Name(u.unit): type(
                "Unit",
                (),
                {
                    "state": pb.UnitStatus.State.Name(u.state),
                    "binary_sha256": u.binary_sha256,
                    "detail": u.detail,
                    "update_mode": u.update_mode,
                },
            )()
            for u in units
        }

    def unit(self, name: str) -> Any:
        return self._by_name[name]

    def names(self) -> list[str]:
        return list(self._by_name)


def helper_units_behind_now(node: Any) -> list[str]:
    """The helper units the node's last heartbeat shows running off the shipped
    build: the same comparison the verdict makes. Empty when they are all on it
    or nothing can be said."""
    try:
        plan = _packaged_helper(node)
        facts = _facts(node)
        units = list(getattr(facts, "helper_units", []) or []) if facts else []
        if isinstance(plan, str) or not units:
            return []
        return _behind(_HeartbeatUnits(units), plan[1])
    except (AttributeError, KeyError, ValueError) as exc:
        logger.debug("helper units of %s could not be read: %s", node.id, exc)
        return []


def helper_state_now(node: Any) -> str | None:
    """:func:`_helper_state_now`, total: whatever goes wrong reading it, the
    listing gets the last recorded state rather than an error."""
    try:
        return _helper_state_now(node)
    except Exception as exc:
        logger.debug("helper state of %s could not be read: %s", node.id, exc)
        return _helper_state.get(getattr(node, "id", ""))


def _helper_state_now(node: Any) -> str | None:
    """``node``'s helper state for the listing, read from the units its last
    heartbeat reported (no call to the node), so a ``pending`` the units have
    since settled is never shown. Only the reason a helper is ``unavailable``
    for comes from the last look; a node with no heartbeat reading keeps what
    was recorded."""
    if _control_without_helper(node):
        return None
    recorded = _helper_state.get(node.id)
    plan = _packaged_helper(node)
    facts = _facts(node)
    units = list(getattr(facts, "helper_units", []) or []) if facts else []
    if isinstance(plan, str):
        return recorded
    from spark_pulse.agent import bundle as agent_bundle

    if agent_bundle.helper_signatures(plan[0]) is None:
        # An unsigned release goes only to a helper that says it accepts one.
        mode = next(
            (u.update_mode for u in units if _unit_name(u) == "ACTIONS"),
            "",
        )
        if mode != UNSIGNED:
            return f"unavailable: {_unsigned_reason(mode)}"
    elif (
        facts is not None
        and getattr(facts, "helper_staged_sha256", "") == plan[1]
        and _stage_signed(node) is False
        and next((u.update_mode for u in units if _unit_name(u) == "ACTIONS"), "")
        == "signed"
    ):
        # A signed helper cannot install the stage it was left (#356).
        return "unavailable: could not stage: the staged helper carries no signature"
    if not units:
        return recorded
    from spark_pulse.agent import helper_registry

    try:
        report = _HeartbeatUnits(units)
        # Only an `actions` that could not be asked is unknown; every other
        # unit is judged on its own below.
        if "ACTIONS" in report._by_name and report.unit("ACTIONS").state == "UNKNOWN":
            return recorded
        # A running unit that reported no digest (an older agent, a cache not
        # filled yet) is unknown, not stale.
        if any(
            report.unit(name).state == "RUNNING" and not report.unit(name).binary_sha256
            for name in helper_registry.UNITS
            if name in report._by_name
        ):
            return recorded
        verdict = _verdict_of(report, plan[1])
    except Exception:
        return recorded
    if verdict == "current":
        with _lock:
            _helper_state[node.id] = "current"
        return "current"
    if verdict is not None:
        return verdict
    # An update would fix it: pending, unless the last look found why it cannot.
    if recorded and recorded.startswith("unavailable"):
        return recorded
    return "pending"


def _settle(node: Any, packaged: str, *, restarting: bool) -> str:
    """After a successful ``UpdateHelper``: read the units again, waiting a
    bounded time for them to come back on the new build."""
    deadline = time.monotonic() + RESTART_WAIT_SECONDS
    verdict: str | None = None
    while True:
        try:
            verdict = _units_verdict(node, packaged, after_update=True)
        except Exception:
            verdict = None
        if verdict == "current" or time.monotonic() >= deadline:
            break
        time.sleep(1.0)
    if verdict is not None:
        return verdict
    if restarting:
        return "pending"
    from spark_pulse import tools
    from spark_pulse.agent import helper_registry

    # The units the node runs: a Mac has `actions` alone.
    try:
        names = tools.helper.status(node).names() or helper_registry.UNITS
    except Exception:
        names = helper_registry.UNITS
    services = " ".join(f"{helper_registry.SERVICES[u]}.service" for u in names)
    return (
        "unavailable: the packaged helper is installed but the units still "
        f"run the previous build; restart {services}"
    )


def forget_node(node_id: str) -> None:
    """Drop everything remembered about ``node_id`` (it was removed)."""
    with _lock:
        _helper_state.pop(node_id, None)
        for keyed in (_restaged, _current_for, _repushed):
            for key in [k for k in keyed if k[0] == node_id]:
                keyed.discard(key)
        for key in [k for k in _helper_final if k[0] == node_id]:
            _helper_final.pop(key, None)
        for key in [k for k in _backoff if k[0] == node_id]:
            _backoff.pop(key, None)


def note_bundle_pushed(node: Any) -> None:
    """Record that the agent bundle was pushed to ``node``, so the helper pass
    does not push it a second time. The node reads ``pending`` only for a
    release it has not been through: a push for one already seen ``current`` or
    already pushed leaves what is recorded."""
    plan = _packaged_helper(node)
    if isinstance(plan, str):
        return
    key = plan[2]
    recorded = _helper_state.get(node.id) or ""
    # Never over a known verdict for this release: a final refusal, an
    # unavailable reason, or a `current` already seen.
    first = (
        key not in _restaged
        and key not in _current_for
        and key not in _helper_final
        and not recorded.startswith("unavailable")
    )
    with _lock:
        _restaged.add(key)
    if first:
        _pending(node)


_node_locks: dict[str, threading.Lock] = {}
_passes_running: set[str] = set()
#: Nodes whose helper an operator is reinstalling over SSH right now.
_reinstalling: set[str] = set()


def _node_lock(node_id: str) -> threading.Lock:
    with _lock:
        return _node_locks.setdefault(node_id, threading.Lock())


def claim_helper(node_id: str) -> Callable[[], None] | None:
    """Hold off the helper's own update of ``node_id`` while an operator
    reinstalls it over SSH: the release to call when done, or ``None`` when an
    update (or another reinstall) is running."""
    lock = _node_lock(node_id)
    if not lock.acquire(blocking=False):
        return None
    with _lock:
        _reinstalling.add(node_id)

    def release() -> None:
        with _lock:
            _reinstalling.discard(node_id)
        lock.release()

    return release


def update_helper(
    node: Any, *, repush: bool = True, retry_failed: bool = False
) -> dict[str, Any]:
    """:func:`_update_helper` under the node's own lock: the sweep, the update
    route's pass and a retry never decide and push for one node at once. A node
    whose helper an operator is reinstalling is left to the next pass, so one
    slow login does not hold up the helpers of every node after it."""
    with _lock:
        if node.id in _reinstalling:
            return {"node_id": node.id, "state": "pending", "pushed": False}
    with _node_lock(node.id):
        return _update_helper(node, repush=repush, retry_failed=retry_failed)


def _update_helper(
    node: Any, *, repush: bool = True, retry_failed: bool = False
) -> dict[str, Any]:
    """Bring a peer's running helper to the one this control plane ships (#302).

    One model: "out of date" is the *running* helper's digest (each unit's own
    ``binary_sha256``) against the packaged one. What the node can install is
    what its **stage** holds, which the agent reports as a fact. If the stage
    does not hold the packaged helper the agent bundle is pushed — at most
    once per packaged digest per node — and the facts are read again before
    acting; a stage still wrong after that is reported as ``could not stage``
    with the agent's reason, never pushed again. Only a RUNNING actions unit is
    asked; a stopped or absent helper is a finding (#303), never an
    auto-install. Nothing is sent for a release without a signature for the
    node's target. The control node is asked the same way but never pushed to:
    its agent stages the helper its own package ships when it starts (#619).
    Never raises for an expected failure.
    """
    from spark_pulse import tools
    from spark_pulse.agent import bundle as agent_bundle
    from spark_pulse.agent import helper_pb2
    from spark_pulse.agent.errors import NodeUnreachable

    if _control_without_helper(node):
        with _lock:
            _helper_state.pop(node.id, None)
        return {"node_id": node.id, "state": "not applicable", "pushed": False}
    plan = _packaged_helper(node)
    if isinstance(plan, str):
        return _helper_unavailable(node, plan)
    agent_target, packaged, key = plan
    # The units first: both on the packaged digest is current, whatever an
    # earlier pass remembered, and clears it.
    verdict = _units_verdict(node, packaged)
    if verdict == "current":
        _forget(key)
        with _lock:
            _current_for.add(key)
        with _lock:
            _helper_state[node.id] = "current"
        return {"node_id": node.id, "state": "current", "pushed": False}
    if verdict is not None:
        with _lock:
            _helper_state[node.id] = verdict
        return {"node_id": node.id, "state": verdict, "pushed": False}
    if agent_bundle.helper_signatures(agent_target) is None:
        # No signature for this release (#356): pushed only to a node whose
        # helper says it installs without one, never to one that verifies.
        mode, error = _update_mode(node)
        if error:
            return _helper_unavailable(
                node,
                f"could not read the helper's update mode: {error}",
                log_once=f"mode:{node.id}:{error}",
            )
        if mode != UNSIGNED:
            reason = _unsigned_reason(mode)
            return _helper_unavailable(
                node, reason, log_once=f"unsigned:{node.id}:{reason}:{packaged}"
            )
    if key in _helper_final:
        return _helper_unavailable(node, _helper_final[key])
    if _backoff.get(key, 0.0) > _now():
        return _helper_unavailable(
            node,
            _helper_state.get(node.id, "").removeprefix("unavailable: ")
            or "refused: untrusted state directory (retrying later)",
        )

    if _staged_digest(node) == packaged and _stage_signed(node) is False:
        # A stage with no signature is installable only by a helper that
        # accepts one: not by one that verifies (#356).
        mode, _ = _update_mode(node)
        if mode == "signed":
            return _helper_unavailable(
                node, "could not stage: the staged helper carries no signature"
            )
    if _staged_digest(node) != packaged:
        reason = _stage_reason(node)
        if STAGE_BEING_CHECKED in reason:
            return _pending(node, detail=reason)
        if node.is_control_plane:
            # Its agent runs from the package, so there is no bundle to push.
            return _helper_unavailable(node, f"could not stage: {reason}")
        # What the agent says is wrong comes before any push: a stage
        # directory that is missing or not writable is not fixed by a bundle.
        # One more push is allowed when the agent already runs the new build
        # and still has an empty stage (an agent too old to stage itself).
        extra = (
            repush
            and key in _restaged
            and key not in _repushed
            and not _staged_digest(node)
            and bool(key[2])
            and _agent_digest(node) == key[2]
        )
        if _cannot_restage(reason) or (key in _restaged and not extra):
            return _helper_unavailable(node, f"could not stage: {reason}")
        if extra:
            with _lock:
                _repushed.add(key)
        report = update_node(node, retry_failed)
        if not report.get("updated"):
            return _helper_unavailable(
                node,
                "could not push the agent bundle: "
                f"{report.get('detail') or 'unknown'}",
            )
        with _lock:
            _restaged.add(key)
        if report.get("helper_error"):
            # The bundle went without the helper: nothing will be staged.
            return _helper_unavailable(node, str(report["helper_error"]))
        # The agent restarts onto the new bundle; the stage is read again, and
        # until facts arrive from the new process the node is pending.
        if _staged_digest(node) != packaged:
            return _pending(node, detail="the bundle was pushed; waiting for the stage")
    try:
        reply = tools.helper.invoke(node, helper_pb2.UpdateHelper())
    except tools.helper.HelperRefused as exc:
        found = _PROTOCOL.search(exc.detail)
        if exc.detail.startswith("protocol mismatch") and found:
            staged, this = found.groups()
            reason = f"needs a reinstall (protocol {this}→{staged})"
            with _lock:
                _helper_final[key] = reason
            return _helper_unavailable(node, reason)
        if exc.detail.startswith("nothing staged"):
            return _helper_unavailable(node, f"could not stage: {exc.detail}")
        reason = f"refused: {exc.detail}"
        final = exc.kind in FINAL_KINDS and not exc.detail.startswith(
            TRANSIENT_REFUSALS
        )
        if exc.detail.startswith("no trust roots"):
            # No root is compiled into this helper: nothing will ever verify.
            reason = "unsigned release"
        if exc.detail.startswith(BACKOFF_REFUSALS):
            with _lock:
                _backoff[key] = _now() + BACKOFF_SECONDS
        elif final:
            # The same bytes are refused the same way again: final for this
            # release, like a protocol mismatch.
            with _lock:
                _helper_final[key] = reason
        return _helper_unavailable(node, reason)
    except tools.helper.HelperOutcomeUnknown:
        # The units restart as part of the update; no answer is not failure.
        with _lock:
            _helper_state[node.id] = "pending"
        return {"node_id": node.id, "state": "pending", "pushed": True}
    except (tools.helper.HelperUnavailable, NodeUnreachable) as exc:
        return _helper_unavailable(node, str(exc))
    with _lock:
        _backoff.pop(key, None)
    verdict = _settle(
        node, packaged, restarting=bool(getattr(reply, "restarting", True))
    )
    if verdict == "current":
        _forget(key)
        with _lock:
            _current_for.add(key)
    with _lock:
        _helper_state[node.id] = verdict
    return {"node_id": node.id, "state": verdict, "pushed": True}


def _pause() -> None:
    time.sleep(POLL_SECONDS)


def _wait_for_agent(node: Any, agent_digest: str) -> bool:
    """Wait, bounded, for ``node``'s agent to report the pushed build."""
    deadline = time.monotonic() + RECONNECT_WAIT_SECONDS
    while True:
        facts = _facts(node)
        if facts is not None and getattr(facts, "binary_sha256", "") == agent_digest:
            return True
        if time.monotonic() >= deadline:
            return False
        _pause()


def _helper_pass(node: Any, retry_failed: bool = False) -> None:
    """The helper pass after a pushed bundle, whatever ``agent_auto_update``
    says: wait (bounded) for the agent to come back on it, keep polling past
    "the staged helper is being checked", then bring the helper along (one
    more push is allowed, as in the sweep). Runs in the background; the state
    it reaches is what ``/api/nodes`` shows."""
    try:
        plan = _packaged_helper(node)
        if isinstance(plan, str):
            _helper_unavailable(node, plan)
            return
        _, packaged, key = plan
        if not key[2]:
            _helper_unavailable(node, "this release ships no agent digest to wait for")
            return
        if not packaged:
            _helper_unavailable(node, "this release ships no helper")
            return
        if not _wait_for_agent(node, key[2]):
            _helper_unavailable(
                node, "the agent did not come back with the pushed release"
            )
            return
        deadline = time.monotonic() + STAGE_CHECK_WAIT_SECONDS
        while (
            _staged_digest(node) != packaged
            and STAGE_BEING_CHECKED in _stage_reason(node)
            and time.monotonic() < deadline
        ):
            _pause()
        update_helper(node, retry_failed=retry_failed)
    except Exception as exc:
        logger.warning("helper pass for %s failed: %s", node.id, exc)
        with _lock:
            _helper_state[node.id] = f"unavailable: {type(exc).__name__}: {exc}"


def _run_pass(node: Any, retry_failed: bool = False) -> None:
    try:
        _helper_pass(node, retry_failed)
    finally:
        with _lock:
            _passes_running.discard(node.id)


def helper_after_update(
    node: Any, report: dict[str, Any], retry_failed: bool = False
) -> str | None:
    """The helper's state for ``POST /api/nodes/{id}/update``, which answers at
    once: a pushed bundle records ``pending`` (never over a known verdict) and
    the helper pass runs in the background; with no push, what the heartbeat
    says. ``None`` for the control node. ``retry_failed`` is the operator's
    explicit update, which the helper's own push follows."""
    if node.is_control_plane:
        return None
    try:
        if not report.get("updated"):
            return helper_state_now(node)
        note_bundle_pushed(node)
        with _lock:
            already = node.id in _passes_running
            _passes_running.add(node.id)
        if not already:
            threading.Thread(
                target=_run_pass,
                args=(node, retry_failed),
                name=f"helper-pass-{node.id[:8]}",
                daemon=True,
            ).start()
        return helper_update_state(node.id)
    except Exception as exc:
        logger.warning("helper state of %s could not be read: %s", node.id, exc)
        return None


def reset() -> None:
    """Forget all remembered helper state (tests, between cases)."""
    with _lock:
        for table in (_helper_state, _helper_final, _backoff, _pushed_at):
            table.clear()
        _passes_running.clear()
        _push_failed.clear()
        _node_locks.clear()
        _reinstalling.clear()
        for keyed in (_restaged, _current_for, _repushed, _reported_unavailable):
            keyed.clear()


def _facts(node: Any) -> Any | None:
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    connection = current.hub.get(node.id) if current is not None else None
    return connection.facts if connection is not None else None


def _agent_digest(node: Any) -> str:
    facts = _facts(node)
    return str(getattr(facts, "binary_sha256", "") or "") if facts else ""


def _staged_digest(node: Any) -> str:
    facts = _facts(node)
    return str(getattr(facts, "helper_staged_sha256", "") or "") if facts else ""


def _stage_signed(node: Any) -> bool | None:
    """Whether the node's stage holds a signature pair: ``None`` when its agent
    does not say (an older agent), which is unknown, never ``False``."""
    facts = _facts(node)
    if facts is None or not facts.HasField("helper_stage_signed"):
        return None
    return bool(facts.helper_stage_signed)


def _stage_reason(node: Any) -> str:
    facts = _facts(node)
    reason = str(getattr(facts, "helper_stage_reason", "") or "") if facts else ""
    return reason or "the node's stage does not hold this release's helper"


def stale_peers() -> list[Any]:
    """Connected peer nodes whose running binary is not the one we ship.

    Decided by the reported ``binary_sha256`` against the packaged digest for
    the node's own architecture (#170).
    A node that reports no digest (an agent too old to send one) counts as
    stale, because that is exactly the version this exists to move past.
    """
    from spark_pulse.agent.bundle import is_current
    from spark_pulse.agent import runtime as agent_runtime
    from spark_pulse.tools import node_registry

    current = agent_runtime.current()
    if current is None:
        return []
    stale: list[Any] = []
    for node in node_registry.admitted_nodes():
        if node.is_control_plane:
            continue
        connection = current.hub.get(node.id)
        if connection is None:
            continue
        digest = str(getattr(connection.facts, "binary_sha256", "") or "")
        platform = str(getattr(connection.facts, "platform", "") or "")
        if is_current(digest, platform):
            continue
        held = rolled_back_reason(connection.facts)
        if held:
            # Pushed once and rolled back: not again every sweep. Said where an
            # operator reads (`needs a look`), not retried.
            logger.debug("%s: %s", node.id, held)
            continue
        stale.append(node)
    return stale


def lacks_liveness_probe(node: str) -> bool:
    """Whether a connected agent says it cannot answer ``ProbeServeProcess``.

    Decided only from what the agent reports: its ``capabilities`` list (#354).
    An agent that sends none predates the list, which is *can't tell*, not
    "lacks it" — and a digest that differs from the shipped one says nothing
    about which operations a build answers. There is no fallback for a node
    that cannot answer (the control plane never sends it a shell), so this is
    what lets a plan and a pre-flight say *update the agent* up front.
    ``node`` is a registry id or an address.
    """
    from spark_pulse import tools
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    if current is None or not node:
        return False
    connection = current.hub.get(node)
    if connection is None:
        try:
            connection = current.hub.get(tools.node_service.node_for(node).id)
        except Exception:  # noqa: BLE001 — an address nothing here knows
            connection = None
    if connection is None:
        return False
    capabilities = list(getattr(connection.facts, "capabilities", None) or [])
    return bool(capabilities) and "probe_serve_process" not in capabilities


def _connected_nodes() -> list[Any]:
    """The admitted nodes with an agent on the wire, the control node included:
    its helper is updated like any other (#619)."""
    from spark_pulse.agent import runtime as agent_runtime
    from spark_pulse.tools import node_registry

    current = agent_runtime.current()
    if current is None:
        return []
    return [
        node
        for node in node_registry.admitted_nodes()
        if current.hub.get(node.id) is not None
    ]


def _auto_update_on() -> bool:
    from spark_pulse.config import config

    return bool(config.agent_auto_update)


def sweep_once() -> None:
    """One pass of the background updater: the agent first, then each helper.

    A node whose agent bundle this pass pushed is not asked about its helper
    here (the bundle carries the helper, and the agent is restarting): its
    helper pass starts in the background and brings the helper along as soon
    as the agent is back, and it is told of the push, so it never pushes a
    second time.
    """
    pushed: set[str] = set()
    for node in stale_peers():
        leadership.loop_progress("agent-update")  # one node done, the next begins
        if _just_pushed(node.id):
            continue
        try:
            report = update_node(node)
        except Exception as exc:  # one node never stops the sweep
            logger.warning("agent update of %s failed: %s", node.id, exc)
            with _lock:
                _push_failed.add(node.id)
            continue
        if report.get("updated"):
            pushed.add(node.id)
            logger.info("auto-updated agent on %s", report["name"])
            # Its helper follows as soon as the agent is back on the new
            # build, in the background, as it does after an operator's Update:
            # not a whole sweep later.
            helper_after_update(node, report)
        else:
            with _lock:
                _push_failed.add(node.id)
            logger.debug(
                "auto-update skipped %s: %s", report["name"], report.get("detail")
            )
    with _lock:
        in_hand = pushed | _passes_running
    for node in _connected_nodes():
        leadership.loop_progress("agent-update")
        try:
            # A node whose pass is running is that pass's, not this sweep's.
            if node.id not in in_hand:
                update_helper(node)
        except Exception as exc:
            logger.warning("helper update of %s failed: %s", node.id, exc)
            with _lock:
                _helper_state[node.id] = f"unavailable: {type(exc).__name__}: {exc}"


def _interval() -> float:
    """The wait before the next pass: short while fresh from a start."""
    if _now() - _started_at < SETTLE_WINDOW_SECONDS:
        return SETTLE_INTERVAL_SECONDS
    return CHECK_INTERVAL_SECONDS


def _run() -> None:
    while not _stop.wait(timeout=_interval()):
        try:
            if _auto_update_on():
                sweep_once()
            leadership.loop_pass("agent-update")
        except Exception as exc:  # a background loop must never die
            leadership.loop_failed("agent-update", exc)
            warn_once(
                logger,
                ("sweep", "agent-update"),
                "agent auto-update sweep failed: %s",
                exc,
            )


def start_updater() -> None:
    global _thread, _started_at
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _started_at = _now()
    _thread = threading.Thread(target=_run, name="agent-auto-update", daemon=True)
    _thread.start()
    logger.info(
        "agent auto-update sweeper started (every %.0fs for %.0fs, then every %.0fs)",
        SETTLE_INTERVAL_SECONDS,
        SETTLE_WINDOW_SECONDS,
        CHECK_INTERVAL_SECONDS,
    )


def stop_updater() -> None:
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)
