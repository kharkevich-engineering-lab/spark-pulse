"""Calling the agent's own helper installer (#361).

Installing the privileged helper is ``spark-pulse-agent install-helper``
(``agent/src/helper_install.rs``): it reads the agent bundle it is handed,
makes the one decision (unchanged / install / repair, a downgrade refused
unless ``--force``, the safety check), writes the root-owned layout, restarts
every helper unit through its socket and asks each a hello. This module is the
control plane's side of that: the arguments, and the reading of the JSON it
prints into the outcome the onboarding report and the doctor carry.

A peer runs the command over the bootstrap SSH session as root through the
installer's :class:`~spark_pulse.agent.bootstrap_probe.PrivilegedRunner`
(:func:`spark_pulse.agent.bootstrap._install_helper`); the control node, never
reached over SSH, runs it from ``spark-pulse install-helper``, where the
command re-runs itself under ``sudo``.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable

__all__ = [
    "LOCAL_TIMEOUT",
    "control_agent_user",
    "install_argv",
    "join_argv",
    "outcome_of",
    "parse_report",
]

LOCAL_TIMEOUT = 10  # seconds, for every subprocess read locally


def install_argv(
    installer: str,
    *,
    agent_user: str,
    bundle: str,
    bundle_sha256: str,
    force: bool = False,
    dry_run: bool = False,
    sudo_password_stdin: bool = False,
) -> list[str]:
    """``<installer> install-helper …`` for the bundle at ``bundle``, held to
    ``bundle_sha256`` by the installer once it has read the file. With
    ``sudo_password_stdin`` the installer reads the sudo password from the
    first line of its stdin; the password itself is never an argument."""
    argv = [
        installer,
        "install-helper",
        "--json",
        "--agent-user",
        agent_user,
        "--bundle",
        bundle,
        "--bundle-sha256",
        bundle_sha256,
    ]
    if force:
        argv.append("--force")
    if dry_run:
        argv.append("--dry-run")
    if sudo_password_stdin:
        argv.append("--sudo-password-stdin")
    return argv


def join_argv(
    installer: str,
    *,
    join: str,
    control: str,
    enroll_target: str,
    pin: str,
    bundle_sha256: str,
    token_file: str | None = None,
    token_stdin: bool = False,
    sudoers: str = "",
    helper: bool = False,
    name: str = "",
) -> list[str]:
    """``<installer> install --join …``: an agent-only machine's whole install.

    The agent installs itself (#359); this is the arguments, nothing more. The
    token is never among them: it is the file, stdin or the environment the
    agent reads it from.
    """
    argv = [
        installer,
        "install",
        "--join",
        join,
        "--control",
        control,
        "--enroll-target",
        enroll_target,
        "--pin",
        pin,
        "--bundle-sha256",
        bundle_sha256,
    ]
    if token_file:
        argv += ["--token-file", token_file]
    if token_stdin:
        argv.append("--token-stdin")
    if sudoers:
        argv += ["--sudoers", sudoers]
    if helper:
        argv.append("--helper")
    if name:
        argv += ["--name", name]
    return argv


def parse_report(text: str) -> dict[str, Any] | None:
    """The JSON report the installer printed, or ``None`` when it printed none
    (a binary too old to know the command, a crash before it could say)."""
    try:
        report = json.loads(text)
    except ValueError:
        return None
    return report if isinstance(report, dict) and "status" in report else None


def outcome_of(report: dict[str, Any] | None, *, code: int, stderr: str = "") -> dict:
    """The outcome dict the onboarding report and the doctor carry:
    ``{"status": installed|unchanged|skipped|failed|dry_run, "reason", "steps",
    "version", "sha256"}``, plus ``refused`` (``downgrade`` · ``invalid_switch``
    · ``unsafe`` · ``stage_mismatch`` · ``activation_failed`` · ``unversioned``), ``note`` (a concession the install made),
    ``notices``, ``answers`` and, for a dry run, ``action`` and ``reasons``."""
    if report is None:
        said = stderr.strip()[:300]
        if "unrecognized subcommand" in said or "unexpected argument" in said:
            said = "this agent does not know `install-helper`; " + said
        return {
            "status": "failed",
            "reason": f"the helper installer printed no report (exit {code})"
            + (f": {said}" if said else ""),
            "steps": [],
            "version": "",
            "sha256": "",
        }
    outcome: dict[str, Any] = {
        "status": str(report.get("status") or "failed"),
        "reason": str(report.get("reason") or ""),
        "steps": list(report.get("steps") or []),
        "version": str(report.get("version") or ""),
        "sha256": str(report.get("sha256") or ""),
    }
    for key in ("refused", "note", "notices", "answers", "action", "reasons"):
        if report.get(key):
            outcome[key] = report[key]
    return outcome


def control_agent_user(run: Callable[..., Any] | None = None) -> str:
    """The account the control node's agent runs as: the system unit's
    ``User=`` (``systemctl show``), else the invoking account when the user
    unit is installed, else ``""`` (unknown). Every subprocess has a timeout."""
    from pathlib import Path

    run = run or subprocess.run
    try:
        shown = run(
            ["systemctl", "show", "spark-pulse.service", "-p", "User", "--value"],
            capture_output=True,
            text=True,
            timeout=LOCAL_TIMEOUT,
        )
        name = (shown.stdout or "").strip() if shown.returncode == 0 else ""
        if name:
            return name
    except (OSError, subprocess.SubprocessError):
        pass
    import pwd

    try:
        invoker = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
        home = pwd.getpwnam(invoker).pw_dir
    except KeyError:
        return ""
    unit = Path(home) / ".config" / "systemd" / "user" / "spark-pulse.service"
    try:
        return invoker if unit.exists() else ""
    except OSError:  # an unreadable home is unknown, not an error
        return ""
