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
After=network.target{docker_after}
{docker_requires}
[Service]
Type=simple
User={user}
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
Environment=SPARK_PULSE_BIND_HOST={host}
{control_env}ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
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
After=network.target{docker_after}

[Service]
Type=simple
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
Environment=SPARK_PULSE_BIND_HOST={host}
{control_env}ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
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


def _home_of(user: str | None) -> Path:
    """The home of ``user``; the invoking user's is ``Path.home()``, as everywhere else."""
    if not user:
        return Path.home()
    try:
        import getpass

        if user == getpass.getuser():
            return Path.home()
    except Exception:  # noqa: BLE001 — fall through to the account database
        pass
    try:
        import pwd

        return Path(pwd.getpwnam(user).pw_dir)
    except (ImportError, KeyError):
        return Path.home()


def _settings_path(user: str | None) -> Path:
    """``settings.json`` in the service user's home, else this user's."""
    return _home_of(user) / ".config" / "spark-pulse" / "settings.json"


def read_control_only(user: str | None) -> bool:
    """Whether the service user's settings.json says ``control_plane.agent: off``."""
    import json

    try:
        data = json.loads(_settings_path(user).read_text())
    except (OSError, ValueError):
        return False
    block = data.get("control_plane") if isinstance(data, dict) else None
    agent = block.get("agent") if isinstance(block, dict) else None
    return agent is False or str(agent).strip().lower() == "off"


def persist_control_only(user: str | None, on: bool) -> None:
    """Write (or clear) ``control_plane.agent`` in the service user's settings.json.

    Owned by the service user, 0600, because the service reads it as them.
    """
    import json

    path = _settings_path(user)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    block = (
        data.get("control_plane") if isinstance(data.get("control_plane"), dict) else {}
    )
    if on:
        block["agent"] = "off"
        data["control_plane"] = block
    else:
        block.pop("agent", None)
        if block:
            data["control_plane"] = block
        else:
            data.pop("control_plane", None)
    created: list[Path] = []
    directory = path.parent
    while not directory.exists():
        created.append(directory)
        directory = directory.parent
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    path.chmod(0o600)
    if user:
        try:
            import pwd

            entry = pwd.getpwnam(user)
            # Everything this wrote is the service user's, never root's.
            for made in [*created, path]:
                os.chown(made, entry.pw_uid, entry.pw_gid)
        except (ImportError, KeyError, PermissionError):
            pass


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
    control_only: bool = False,
) -> str:
    """Render systemd unit content for system or user scope.

    ``control_only`` writes ``SPARK_PULSE_CONTROL_AGENT=off`` into the unit and
    drops the dependency on Docker, which that machine need not have.
    """
    template = _USER_SERVICE_TEMPLATE if scope == "user" else _SYSTEM_SERVICE_TEMPLATE
    return template.format(
        user=user,
        docker_after="" if control_only else " docker.service",
        docker_requires="" if control_only else "Requires=docker.service\n",
        control_env=(
            "Environment=SPARK_PULSE_CONTROL_AGENT=off\n" if control_only else ""
        ),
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
    control_only: bool = False,
) -> None:
    """Install the systemd service unit file and environment file."""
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
    if control_only:
        # The EnvironmentFile is read after Environment=, so it is the file that
        # has to say it for a hand-edited unit or a later reinstall to agree.
        env_content += "SPARK_PULSE_CONTROL_AGENT=off\n"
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
        control_only=control_only,
    )
    service_file = unit_dir / SERVICE_NAME
    service_file.write_text(service_content)
    if scope == "system":
        service_file.chmod(0o644)

    # Reload systemd and enable
    _run_cmd(_systemctl_cmd(["daemon-reload"], scope=scope))
    _run_cmd(_systemctl_cmd(["enable", SERVICE_NAME], scope=scope))

    if start:
        _run_cmd(_systemctl_cmd(["start", SERVICE_NAME], scope=scope))


def uninstall_systemd(scope: ServiceScope = "system") -> None:
    """Remove the systemd service unit and env file."""
    service_file = _get_unit_dir(scope) / SERVICE_NAME
    env_file = _get_env_file(scope)

    _run_cmd(_systemctl_cmd(["stop", SERVICE_NAME], scope=scope), check=False)
    _run_cmd(_systemctl_cmd(["disable", SERVICE_NAME], scope=scope), check=False)
    _run_cmd(_systemctl_cmd(["daemon-reload"], scope=scope), check=False)

    for f in (service_file, env_file):
        if f.exists():
            f.unlink()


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
