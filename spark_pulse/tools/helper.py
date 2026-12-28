"""The privileged helper, as the control plane talks to it (#249).

The helper is two root services on a node (``serve`` and ``actions``, #248)
that the node's *agent* reaches over unix sockets. The control plane never
touches either: it names a node and a unit, and that node's agent relays the
bytes (``InvokeHelper``) or reports what it found (``GetHelperStatus``). This
module is the typed layer over that: Python over ``helper_pb2``, reaching the
node only through its node service, so ``tests/test_no_local_operations.py``
holds it to the same rule as every other tool.

Two rules from the rest of the system apply here:

* **The control plane, not the agent, picks the unit.** :func:`unit_of` reads
  it from the request message's ``action`` option, so a new action never needs
  an agent release.
* **Unknown is not absent, and one unit is not the other.** Each unit has its
  own state; a node whose agent is too old to ask, or that could not be asked,
  reads ``UNKNOWN`` with the reason, never ``ABSENT``; and everything that
  depends on the helper degrades to an explained absence, not a missing number.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from typing import Any

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import helper_pb2, helper_registry
from spark_pulse.agent.errors import (
    NO_OP_TEXT,
    AgentError,
    NodeOperationError,
    NodeUnreachable,
    UnreachableReason,
    agent_too_old,
)

logger = logging.getLogger(__name__)

__all__ = [
    "HelperError",
    "HelperOutcomeUnknown",
    "HelperRefused",
    "is_partial",
    "partial_detail",
    "HelperUnavailable",
    "INVOKE_TIMEOUT",
    "invoke_timeout",
    "STATES",
    "UNITS",
    "UnitReading",
    "report_of",
    "unreadable",
    "ainvoke",
    "available",
    "invoke",
    "status",
    "unit_of",
]

#: The helper's units, by the ``Unit`` enum's names.
UNITS = helper_registry.UNITS

#: The states a unit reports, by the ``UnitStatus.State`` enum's names.
STATES = tuple(pb.UnitStatus.State.keys())

#: What the agent adds to the longest action's timeout when it bounds its own
#: read of the helper's reply (``MARGIN`` in ``helper/src/client.rs``, held to
#: this by ``tests/test_helper_status.py``), and what this side adds beyond
#: that so the agent's answer, not this deadline, is what a slow action
#: produces.
AGENT_READ_MARGIN = 5
INVOKE_SLACK = 25

#: The wait for a relayed request, derived from the timeouts the proto declares
#: (``timeout_seconds``, exported through the generated registry and held to
#: each action's Rust ``TIMEOUT`` by a helper test), so a longer action is
#: waited for without a number here being edited.
INVOKE_TIMEOUT = float(
    helper_registry.longest_timeout() + AGENT_READ_MARGIN + INVOKE_SLACK
)


def invoke_timeout(request: Any) -> float:
    """The wait for one relayed request: its own action's declared
    ``timeout_seconds`` plus what the agent and this side add, so a short
    action that hangs is not waited on for as long as the slowest. An action
    with no declared time (``Hello``, ``Ping``) waits the longest."""
    name = type(request).DESCRIPTOR.name
    declared = next(
        (a.timeout_seconds for a in helper_registry.actions() if a.name == name), 0
    )
    if not declared:
        return INVOKE_TIMEOUT
    return float(declared + AGENT_READ_MARGIN + INVOKE_SLACK)


_ids = itertools.count(1)


class HelperError(RuntimeError):
    """Base of what talking to the helper can raise."""


class HelperUnavailable(HelperError):
    """The unit could not be reached or cannot be spoken to.

    ``state`` is the unit's ``UnitStatus.State`` name: ``STOPPED``, ``ABSENT``,
    ``INCOMPATIBLE``, ``REFUSED``, or ``UNKNOWN`` for an agent too old to relay.
    The request was **not** acted on.
    """

    def __init__(self, unit: str, state: str, detail: str = ""):
        self.unit = unit
        self.state = state
        self.detail = detail
        super().__init__(
            f"the {unit} helper unit is {state}: {detail}"
            if detail
            else f"the {unit} helper unit is {state}"
        )


class HelperOutcomeUnknown(HelperError):
    """The request reached the unit and no reply came back in time: it may have
    been carried out. Never retry it as though it had not been."""

    def __init__(self, unit: str, detail: str = ""):
        self.unit = unit
        self.detail = detail
        super().__init__(f"the {unit} helper unit did not answer: {detail}")


class HelperRefused(HelperError):
    """The helper answered with a ``Failure``: it understood and said no."""

    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.detail = detail
        super().__init__(f"the helper refused ({kind}): {detail}")


#: What a helper older than the ``PARTIAL`` kind opened a half-done failure's
#: detail with (``FAILED``, ``partial: ...``). Pinned by
#: ``tests/test_agent_text_contract.py``.
_LEGACY_PARTIAL = "partial: "


def is_partial(exc: HelperRefused) -> bool:
    """Whether the helper changed something and then failed, so the target is
    half-done and the same repair must not be run again another way.

    The one place that is decided, and every caller treats it as never-retry:
    the typed ``PARTIAL`` kind, and for a helper that predates it ``FAILED``
    with ``partial: `` opening the detail."""
    return exc.kind == "PARTIAL" or (
        exc.kind == "FAILED" and exc.detail.startswith(_LEGACY_PARTIAL)
    )


def partial_detail(exc: HelperRefused) -> str:
    """What the helper says was done, without the legacy opening."""
    return exc.detail.removeprefix(_LEGACY_PARTIAL)


@dataclass(frozen=True)
class UnitReading:
    """One unit as its node's agent found it."""

    unit: str
    state: str
    version: str = ""
    binary_sha256: str = ""
    protocol_version: int = 0
    capabilities: tuple[str, ...] = ()
    unavailable: tuple[tuple[str, str], ...] = ()
    detail: str = ""
    #: How the helper would accept an update (#356): ``signed``, ``unsigned``,
    #: ``unavailable``; empty from a helper that predates the field or a unit
    #: that is not running.
    update_mode: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit": self.unit,
            "state": self.state,
            "version": self.version,
            "binary_sha256": self.binary_sha256,
            "protocol_version": self.protocol_version,
            "capabilities": list(self.capabilities),
            "unavailable": [
                {"capability": c, "reason": r} for c, r in self.unavailable
            ],
            "detail": self.detail,
            "update_mode": self.update_mode,
        }


@dataclass(frozen=True)
class HelperReport:
    """Both units, and why they read as they do when the node could not say."""

    units: tuple[UnitReading, ...] = field(default_factory=tuple)
    reason: str = ""

    def unit(self, name: str) -> UnitReading:
        """The reading of ``name``. A unit this node does not run (a Mac's
        ``serve``) is ``ABSENT`` and says so: it is known not to be there."""
        found = next((u for u in self.units if u.unit == name), None)
        if found is not None:
            return found
        return UnitReading(
            unit=name, state="ABSENT", detail=f"this node runs no {name} unit"
        )

    def names(self) -> list[str]:
        return [u.unit for u in self.units]

    def to_dict(self) -> dict[str, Any]:
        return {"units": [u.to_dict() for u in self.units], "reason": self.reason}


def unit_of(request: Any) -> str:
    """The unit that hosts ``request``, from its message's ``action`` option.

    ``request`` is one of the actions in ``HelperRequest``'s oneof. ``Hello``
    and ``Ping`` are hosted by either unit, so they have no unit of their own:
    the caller names one to :func:`invoke`.
    """
    unit = helper_registry.unit_for(type(request).DESCRIPTOR.name)
    if unit not in UNITS:
        raise ValueError(
            f"{type(request).DESCRIPTOR.name} is hosted by either unit; name one"
        )
    return unit


def _node_ref(node: Any) -> Any:
    """The node reference for a registry record (or one already a reference)."""
    if not hasattr(node, "is_control_plane"):
        return node
    if node.is_control_plane:
        return tools.node_service.control_node(address=node.address or "")
    return tools.node_service.node_for(
        node.address, ssh_user=getattr(node, "ssh_user", "") or ""
    )


def _service(node: Any, services: Any | None) -> Any:
    resolve = services if services is not None else tools.node_service.NodeServices()
    return resolve(_node_ref(node))


def _split(text: str) -> tuple[str, str]:
    """``"<STATE>: <detail>"`` as the agent writes it."""
    state, _, detail = text.partition(": ")
    if state in STATES:
        return state, detail
    return "UNKNOWN", text


def _reading(unit: Any) -> UnitReading:
    return UnitReading(
        unit=helper_pb2.Unit.Name(unit.unit),
        state=pb.UnitStatus.State.Name(unit.state),
        version=unit.version,
        binary_sha256=unit.binary_sha256,
        protocol_version=unit.protocol_version,
        capabilities=tuple(unit.capabilities),
        unavailable=tuple((u.capability, u.reason) for u in unit.unavailable),
        detail=unit.detail,
        update_mode=unit.update_mode,
    )


def _unknown(reason: str, units: tuple[str, ...] = UNITS) -> HelperReport:
    return HelperReport(
        units=tuple(UnitReading(unit=u, state="UNKNOWN", detail=reason) for u in units),
        reason=reason,
    )


def unreadable(exc: BaseException, units: tuple[str, ...] = UNITS) -> HelperReport:
    """What a failed ``GetHelperStatus`` reads as: ``UNKNOWN`` for both units
    with the reason. Anything that is not the node or its transport failing is
    a bug and is re-raised, so it surfaces rather than reading as a node."""
    if isinstance(exc, NodeUnreachable):
        return _unknown(f"the node's agent could not be reached: {exc}", units)
    if isinstance(exc, NodeOperationError):
        if agent_too_old(exc):
            return _unknown(
                "the node's agent is older than the helper protocol "
                f"({NO_OP_TEXT}); update it",
                units,
            )
        return _unknown(f"{exc.error_type}: {exc.error_message}", units)
    if isinstance(exc, (AgentError, OSError, TimeoutError, asyncio.TimeoutError)):
        # The transport's own failures: the node could not be asked.
        return _unknown(f"the node could not be asked: {exc}", units)
    raise exc


def report_of(answer: Any, units: tuple[str, ...] | None = UNITS) -> HelperReport:
    """The agent's ``HelperStatus`` as a report. The agent answers every unit
    its platform runs (``units``); one it left out is not known, not absent.
    ``None`` when the platform is not known: the units are the ones it answered."""
    readings = {r.unit: r for r in (_reading(u) for u in answer.units)}
    if units is None:
        units = tuple(readings) or UNITS
    return HelperReport(
        units=tuple(
            readings.get(u)
            or UnitReading(unit=u, state="UNKNOWN", detail="the agent did not say")
            for u in units
        )
    )


def status(node: Any, services: Any | None = None) -> HelperReport:
    """Each of the node's helper units, read live through its agent.

    An agent older than the helper ops, or one that could not be asked, is
    ``UNKNOWN`` for both units with the reason: never ``ABSENT``, which is a
    finding the agent has to make. Nothing here raises for an unreachable node.
    """
    node_id = str(getattr(node, "id", "") or "")
    platform = tools.node_facts.platform_of(node_id) if node_id else ""
    # Not known: what the agent answers is the list (a Mac says `actions`).
    units = helper_registry.units_on(platform) if platform else None
    try:
        answer = _service(node, services).get_helper_status()
    except Exception as exc:
        try:
            return unreadable(exc, units or UNITS)
        except Exception:
            # A bug, not an unreachable node: say so loudly and let it surface.
            logger.error("reading the helper status failed unexpectedly", exc_info=exc)
            raise
    return report_of(answer, units)


def available(node: Any, unit: str, services: Any | None = None) -> bool:
    """True only when ``unit`` is ``RUNNING`` on the node right now."""
    return status(node, services).unit(unit).state == "RUNNING"


def _prepare(request: Any, unit: str | None) -> tuple[str, bytes]:
    """The unit a request goes to and its encoded envelope."""
    declared = helper_registry.unit_for(type(request).DESCRIPTOR.name)
    if unit is None:
        unit = unit_of(request)
    elif declared in UNITS and declared != unit:
        raise ValueError(
            f"{type(request).DESCRIPTOR.name} is hosted by {declared}, not {unit}"
        )
    envelope = helper_pb2.HelperRequest(id=next(_ids))
    member = next(
        m
        for m in helper_pb2.HelperRequest.DESCRIPTOR.oneofs_by_name["action"].fields
        if m.message_type is type(request).DESCRIPTOR
    )
    getattr(envelope, member.name).CopyFrom(request)
    return unit, envelope.SerializeToString()


def _translate(exc: BaseException, unit: str) -> BaseException:
    """What a failed relay means: a helper error to raise, or ``exc`` itself
    (an unreachable *node* is not a statement about the helper)."""
    if isinstance(exc, NodeUnreachable):
        # The agent took a request and the answer never came back: the helper
        # may have acted. Not being connected at all is not that.
        if exc.reason is UnreachableReason.TIMED_OUT:
            return HelperOutcomeUnknown(unit, "the node's agent did not answer in time")
        return exc
    if isinstance(exc, NodeOperationError):
        if exc.error_type in ("HelperUnavailable", "HelperNotDelivered"):
            state, detail = _split(exc.error_message)
            return HelperUnavailable(unit, state, detail)
        if exc.error_type == "HelperProtocolError":
            state, detail = _split(exc.error_message)
            return HelperUnavailable(unit, "INCOMPATIBLE", detail)
        if exc.error_type == "HelperTimeout":
            return HelperOutcomeUnknown(unit, exc.error_message)
        if agent_too_old(exc):
            return HelperUnavailable(
                unit, "UNKNOWN", f"the node's agent is too old to relay ({NO_OP_TEXT})"
            )
    return exc


def _decode(answer: Any) -> Any:
    reply = helper_pb2.HelperReply.FromString(answer.reply)
    outcome = reply.WhichOneof("outcome")
    if outcome is None:
        raise HelperRefused("UNSPECIFIED", "the helper answered with no outcome")
    if outcome == "failure":
        raise HelperRefused(
            helper_pb2.FailureKind.Name(reply.failure.kind), reply.failure.detail
        )
    return getattr(reply, outcome)


def invoke(
    node: Any,
    request: Any,
    *,
    unit: str | None = None,
    services: Any | None = None,
) -> Any:
    """Send one action to the node's helper and return its typed reply.

    ``request`` is the action message (``helper_pb2.WriteKernelKnobs(...)``);
    the unit comes from its declaration unless the action is hosted by either
    (``Hello``, ``Ping``), when ``unit`` names one. Raises
    :class:`HelperUnavailable` (nothing was done), :class:`HelperOutcomeUnknown`
    (it may have been) or :class:`HelperRefused` (the helper said no); an
    unreachable *node* raises ``NodeUnreachable`` untouched, because that is not
    a statement about the helper.
    """
    unit, body = _prepare(request, unit)
    try:
        answer = _service(node, services).invoke_helper(
            helper_pb2.Unit.Value(unit), body, invoke_timeout(request)
        )
    except (NodeUnreachable, NodeOperationError) as exc:
        translated = _translate(exc, unit)
        if translated is exc:
            raise
        raise translated from None
    return _decode(answer)


async def ainvoke(ops: Any, request: Any, *, unit: str | None = None) -> Any:
    """:func:`invoke` for a caller that already holds the node's agent
    operations (``NodeOperations``): the doctor, which reaches nodes through the
    hub rather than a node service. Same unit choice, same errors."""
    unit, body = _prepare(request, unit)
    try:
        answer = await ops.invoke_helper(
            helper_pb2.Unit.Value(unit), body, invoke_timeout(request)
        )
    except (NodeUnreachable, NodeOperationError) as exc:
        translated = _translate(exc, unit)
        if translated is exc:
            raise
        raise translated from None
    return _decode(answer)
