"""Systemd service management for spark-pulse."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Literal


SERVICE_NAME = "spark-pulse.service"
ServiceScope = Literal["system", "user"]

#: No ``NoNewPrivileges`` in either unit, and no sandboxing in the user one.
#: The control node's agent is this service's child, and it is what runs the
#: memory and fabric operations' ``sudo -n`` lines: under ``NoNewPrivileges``
#: sudo refuses outright ("the no new privileges flag is set"), and in a user
#: unit ``ProtectSystem``/``PrivateTmp`` put the service in a user namespace
#: where ``/etc/sudo.conf`` reads as owned by uid 65534 and sudo refuses that
#: too. Seen on the cluster as a control node whose memory was never once
#: compacted, while its peer's was every time.
_SYSTEM_SERVICE_TEMPLATE = """\
[Unit]
Description=Spark Pulse Web UI
After=network.target docker.service
Requires=docker.service

[Service]
Type=simple
User={user}
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
Environment=SPARK_PULSE_BIND_HOST={host}
ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
ProtectSystem=full
ReadWritePaths={data_dir}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""

_USER_SERVICE_TEMPLATE = """\
[Unit]
Description=Spark Pulse Web UI
After=network.target docker.service

[Service]
Type=simple
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
Environment=SPARK_PULSE_BIND_HOST={host}
ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
"""

ENV_TEMPLATE = """\
WEBUI_PORT={port}
"""

_SYSTEMD_DIR = Path("/etc/systemd/system")


def _get_package_dir() -> Path:
    """Get the spark_pulse package directory."""
    return Path(__file__).resolve().parent


def _get_service_dir(scope: ServiceScope = "system") -> Path:
    """Get the service working directory by scope."""
    if scope == "user":
        return Path.home() / ".local" / "share" / "spark-pulse"
    return Path("/var/lib/spark-pulse")


def _get_env_file(scope: ServiceScope = "system") -> Path:
    """Get the environment file path by scope."""
    if scope == "user":
        return Path.home() / ".config" / "spark-pulse" / "spark-pulse.env"
    return Path("/etc/spark-pulse.env")


def _get_unit_dir(scope: ServiceScope = "system") -> Path:
    """Get the systemd unit directory by scope."""
    if scope == "user":
        return Path.home() / ".config" / "systemd" / "user"
    return _SYSTEMD_DIR


def _systemctl_cmd(args: list[str], scope: ServiceScope = "system") -> list[str]:
    """Build a systemctl command for the selected scope."""
    cmd = ["systemctl"]
    if scope == "user":
        cmd.append("--user")
    cmd.extend(args)
    return cmd


def _render_service_content(
    *,
    scope: ServiceScope,
    user: str,
    work_dir: Path,
    env_file: Path,
    host: str,
    port: int,
    data_dir: Path,
) -> str:
    """Render systemd unit content for system or user scope."""
    template = _USER_SERVICE_TEMPLATE if scope == "user" else _SYSTEM_SERVICE_TEMPLATE
    return template.format(
        user=user,
        work_dir=str(work_dir),
        python_exe=sys.executable,
        host=host,
        port=port,
        env_file=str(env_file),
        data_dir=str(data_dir),
    )


def install_systemd(
    host: str = "127.0.0.1",
    port: int = 8100,
    user: str | None = None,
    start: bool = True,
    scope: ServiceScope = "system",
) -> list[str]:
    """Install the systemd service unit file and environment file.

    A system-scope install also writes the control node's agent the same three
    sudoers drop-ins (fabric, memory, node clean-ups) a peer's install writes
    (:func:`spark_pulse.agent.bootstrap.write_agent_dropins`), validated with
    ``visudo`` before they are moved into place. A user-scope install has no
    root to write them, and says which features that costs. Returns what the
    operator should be told: one line per drop-in not installed, or per feature
    a user-scope install cannot offer.
    """
    if user is None:
        user = os.environ.get("USER", "spark")

    package_dir = _get_package_dir()
    work_dir = _get_service_dir(scope)
    data_dir = package_dir / "data"
    env_file = _get_env_file(scope)
    unit_dir = _get_unit_dir(scope)

    if scope == "user":
        unit_dir.mkdir(parents=True, exist_ok=True)
        env_file.parent.mkdir(parents=True, exist_ok=True)

    work_dir.mkdir(parents=True, exist_ok=True)

    # Create env file
    env_content = ENV_TEMPLATE.format(port=port)
    env_file.write_text(env_content)
    if scope == "system":
        env_file.chmod(0o644)

    # Create service unit
    service_content = _render_service_content(
        scope=scope,
        user=user,
        work_dir=work_dir,
        env_file=env_file,
        host=host,
        port=port,
        data_dir=data_dir,
    )
    service_file = unit_dir / SERVICE_NAME
    service_file.write_text(service_content)
    if scope == "system":
        service_file.chmod(0o644)

    # Reload systemd and enable
    _run_cmd(_systemctl_cmd(["daemon-reload"], scope=scope))
    _run_cmd(_systemctl_cmd(["enable", SERVICE_NAME], scope=scope))

    notes = _agent_privilege_notes(user, scope)

    if start:
        _run_cmd(_systemctl_cmd(["start", SERVICE_NAME], scope=scope))
    return notes


def _agent_privilege_notes(user: str, scope: ServiceScope) -> list[str]:
    """Write the agent's sudoers drop-ins (system scope) or say what a user
    scope cannot do, as lines for the operator."""
    from spark_pulse.agent import bootstrap

    if scope == "user":
        features = ", ".join(d.feature for d in bootstrap.SUDOERS_DROPINS)
        return [
            "A user-scope install cannot write /etc/sudoers.d, so this machine's "
            f"agent cannot do these without a password: {features}. "
            "Run 'sudo spark-pulse install' for a system install to enable them."
        ]
    features = {d.name: d.feature for d in bootstrap.SUDOERS_DROPINS}
    return [
        f"Not installed: {result.path} ({result.reason}); this machine's agent "
        f"cannot {features[result.name]} until it is."
        for result in bootstrap.write_agent_dropins(user)
        if not result.written
    ]


def uninstall_systemd(scope: ServiceScope = "system") -> None:
    """Remove the systemd service unit and env file, and (system scope) the
    agent's sudoers drop-ins."""
    service_file = _get_unit_dir(scope) / SERVICE_NAME
    env_file = _get_env_file(scope)

    _run_cmd(_systemctl_cmd(["stop", SERVICE_NAME], scope=scope), check=False)
    _run_cmd(_systemctl_cmd(["disable", SERVICE_NAME], scope=scope), check=False)
    _run_cmd(_systemctl_cmd(["daemon-reload"], scope=scope), check=False)

    for f in (service_file, env_file):
        if f.exists():
            f.unlink()

    if scope == "system":
        from spark_pulse.agent import bootstrap

        bootstrap.remove_agent_dropins()


def start_server(scope: ServiceScope = "system") -> None:
    """Start the systemd service."""
    _run_cmd(_systemctl_cmd(["start", SERVICE_NAME], scope=scope))


def stop_server(scope: ServiceScope = "system") -> None:
    """Stop the systemd service."""
    _run_cmd(_systemctl_cmd(["stop", SERVICE_NAME], scope=scope))


def get_status(scope: ServiceScope = "system") -> str:
    """Get the systemd service status."""
    try:
        result = _run_cmd(
            _systemctl_cmd(["is-active", SERVICE_NAME], scope=scope), check=False
        )
        return result.stdout.strip()
    except FileNotFoundError:
        return "not-installed"
    except subprocess.CalledProcessError:
        return "not-found"


def _run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    """Run a command and return the result."""
    return subprocess.run(cmd, capture_output=True, text=True, check=check)
