"""The privileged helper, one finding per unit (#303).

The helper is two root services on a node (``serve`` and ``actions``), and a
node can have one running and the other stopped, so the doctor says so per
unit: ``helper-serve`` and ``helper-actions``. Pure: the doctor reads each
unit through the node's agent (``GetHelperStatus``, no probe command) and
hands the readings here. Category ``agent``, tier ``light``.

What each finding says is what the node *loses* while the unit is down, and
how to get it back from where the doctor stands: a re-run of the install over
SSH where the registry holds an SSH user (``fixable-here``), the join command
with ``--helper`` on a node enrolled without SSH, ``spark-pulse install-helper``
on the control node. A unit the agent could not be asked about is ``unknown``,
never ``absent``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Iterable

from spark_pulse.agent.helper_install import refuses_downgrade
from spark_pulse.agent.doctor_checks.model import (
    FIXABLE,
    NEEDS_HUMAN,
    NOTHING_TO_DO,
    Finding,
)

CATEGORY = "agent"
TIER = "light"

#: The finding ids, by unit name.
CHECK_IDS = {
    "SERVE": "helper-serve",
    "ACTIONS": "helper-actions",
    "CACHES": "helper-caches",
}

#: What a node gives up while the unit is not running.
LOSES = {
    "SERVE": "eBPF events and the privileged reads the memory and kernel "
    "checks rely on",
    "ACTIONS": "memory compaction through the helper and the root repairs "
    "it performs",
    "CACHES": "giving the engine caches back to the operator through the helper",
}

#: The state the agent reports, in words.
_STATE = {
    "ABSENT": "not installed",
    "STOPPED": "stopped",
    "INCOMPATIBLE": "running an incompatible protocol",
    "REFUSED": "refusing this agent",
}

CONTROL_REMEDY = "spark-pulse install-helper"
JOIN_REMEDY = "re-run the node's join command with --helper"
SSH_REMEDY = "re-run the helper install over SSH"


def _remedy(control_node: bool, ssh: bool, installable: bool = True) -> tuple[str, str]:
    """``(verdict, remedy)`` for a unit that has to be (re)installed."""
    if control_node:
        return NEEDS_HUMAN, f"run `{CONTROL_REMEDY}` on the control node"
    if ssh and not installable:
        return (
            NEEDS_HUMAN,
            "this control plane ships no helper build for this node's platform",
        )
    if ssh:
        return FIXABLE, SSH_REMEDY
    return NEEDS_HUMAN, f"on the node, {JOIN_REMEDY}"


def currency(
    unit: Any,
    current: Callable[[Any], bool] | None,
    shipped_version: str = "",
) -> str:
    """How a unit stands against the helper this control plane ships:
    ``current``, ``out_of_date``, ``newer`` (an install would be refused as a
    downgrade), ``unreported`` (no digest to compare) or ``""`` (not running, or
    nothing is packaged to compare against)."""
    if unit.state != "RUNNING" or current is None:
        return ""
    if not unit.binary_sha256:
        return "unreported"
    if current(unit):
        return "current"
    return (
        "newer" if refuses_downgrade(unit.version, shipped_version) else "out_of_date"
    )


def served_capabilities(
    units: Iterable[Any],
    current: Callable[[Any], bool] | None,
    shipped_version: str = "",
) -> frozenset[str]:
    """What the helper's actions unit serves right now: its capabilities when
    it is running and current (or nothing is packaged to judge it by), and
    nothing otherwise, so an absent or out-of-date helper changes no finding."""
    for unit in units:
        if unit.unit != "ACTIONS" or unit.state != "RUNNING":
            continue
        if (
            current is not None
            and currency(unit, current, shipped_version) != "current"
        ):
            continue
        return frozenset(unit.capabilities)
    return frozenset()


def evaluate_helper(
    units: Iterable[Any],
    *,
    control_node: bool = False,
    ssh: bool = False,
    reason: str = "",
    current: Callable[[Any], bool] | None = None,
    shipped_version: str = "",
    installable: bool = True,
) -> list[Finding]:
    """One finding per unit, from the units as ``tools.helper`` read them.

    A helper that was never installed (``ABSENT``) is not a fault: it reads
    ``ok`` and says what the node goes without. ``STOPPED``, ``INCOMPATIBLE``,
    ``REFUSED`` and an out-of-date unit warn.

    ``ssh`` says whether the doctor can log in to treat; ``current`` is whether
    a unit runs the helper this control plane ships (``None`` when nothing is
    packaged to compare against, so no judgement is made); ``shipped_version``
    is that helper's version; ``installable`` says a build is shipped for the
    node's platform. ``Finding.install`` is set where a treat that names the
    helper could install it: never for the control node, a node with no login,
    or a helper newer than the shipped one (refused as a downgrade). The doctor
    narrows it further once it knows how the login went.
    """
    findings: list[Finding] = []
    for unit in units:
        name = unit.unit
        label = name.lower()
        state = unit.state
        version = f" ({unit.version})" if unit.version else ""
        verdict, remedy = _remedy(control_node, ssh, installable)
        offered = verdict == FIXABLE
        install = False
        stood = currency(unit, current, shipped_version)
        # Reported, not a warning: root allowed it in helper.toml (#356).
        mode = getattr(unit, "update_mode", "")
        updates = ""
        if state == "RUNNING":
            if mode == "unsigned":
                updates = "; updates unsigned (allowed by helper.toml)"
            elif mode == "":
                # Information, not a fault: an older helper does not say.
                updates = "; its update mode is not reported (an older helper)"
        if state == "RUNNING":
            if stood == "unreported":
                finding = Finding(
                    CHECK_IDS[name],
                    "ok",
                    f"the {label} helper unit is running{version}; "
                    f"its digest was not reported{updates}",
                )
            elif stood in ("out_of_date", "newer"):
                if stood == "newer":
                    verdict, remedy = (
                        NEEDS_HUMAN,
                        f"this node's helper ({unit.version}) is newer than the "
                        f"one shipped ({shipped_version}); to replace it anyway "
                        + (
                            "run `spark-pulse install-helper --force` on the "
                            "control node"
                            if control_node
                            else "reinstall with force_helper"
                        ),
                    )
                    offered = False
                install = offered
                finding = Finding(
                    CHECK_IDS[name],
                    "warn",
                    f"the {label} helper unit is out of date: it runs "
                    f"{unit.version or 'an unknown version'} "
                    f"[{unit.binary_sha256[:12]}], not the helper this control "
                    "plane ships",
                    verdict=verdict,
                    remedy=remedy,
                )
            elif mode == "unavailable":
                finding = Finding(
                    CHECK_IDS[name],
                    "warn",
                    f"the {label} helper unit is running{version}; helper cannot "
                    "update itself: allow_unsigned_updates is off; reinstall to "
                    "update",
                    verdict=NEEDS_HUMAN,
                    remedy="set allow_unsigned_updates = true in "
                    "/etc/spark-pulse/helper.toml and restart the helper units, "
                    "or reinstall the helper by hand to update it",
                )
            else:
                finding = Finding(
                    CHECK_IDS[name],
                    "ok",
                    f"the {label} helper unit is running{version}{updates}",
                )
        elif state == "UNKNOWN":
            finding = Finding(
                CHECK_IDS[name],
                "unknown",
                reason
                or unit.detail
                or f"the {label} helper unit could not be asked: the node's "
                "agent is too old to report it",
                verdict=NOTHING_TO_DO,
            )
        elif state == "ABSENT":
            # Never installed is a choice, not a fault: the node still runs.
            install = offered
            finding = Finding(
                CHECK_IDS[name],
                "ok",
                f"the {label} helper unit is not installed: this node goes "
                f"without {LOSES[name]}",
                remedy=remedy,
            )
        else:
            install = offered
            finding = Finding(
                CHECK_IDS[name],
                "warn",
                f"the {label} helper unit is {_STATE.get(state, state.lower())}: "
                f"this node loses {LOSES[name]}"
                + (f" ({unit.detail})" if unit.detail else ""),
                verdict=verdict,
                remedy=remedy,
            )
        findings.append(
            replace(
                finding,
                channel="agent",
                category=CATEGORY,
                tier=TIER,
                install=install,
            )
        )
    return findings


def unknown_findings(reason: str) -> list[Finding]:
    """Every unit ``unknown` with the reason: nothing could be read."""
    return [
        Finding(
            check,
            "unknown",
            reason,
            channel="agent",
            category=CATEGORY,
            tier=TIER,
        )
        for check in CHECK_IDS.values()
    ]


def cannot_install(finding: Finding, reason: str) -> Finding:
    """A finding whose install is not offered: it is for a person, with why."""
    return (
        replace(finding, install=False, verdict=NEEDS_HUMAN, remedy=reason)
        if finding.status in ("warn", "broken")
        else replace(finding, install=False, remedy=reason)
    )
