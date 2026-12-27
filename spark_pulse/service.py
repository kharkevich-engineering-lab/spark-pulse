"""Systemd service management for spark-pulse."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal, NamedTuple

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


def default_service_user() -> str:
    """The service user when none is named: the invoking user, else ``spark``.

    Under ``sudo`` that is the user who ran it, not root.
    """
    user = os.environ.get("USER") or "spark"
    sudo_user = os.environ.get("SUDO_USER")
    if user == "root" and sudo_user and sudo_user != "root":
        return sudo_user
    return user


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
    except (ImportError, KeyError) as exc:
        # Never the invoking user's home: that would write another account's
        # settings under the wrong owner.
        raise SettingsFileError(
            f"cannot find the account '{user}' to locate its settings.json; "
            "name an existing --service-user"
        ) from exc


def _settings_path(user: str | None) -> Path:
    """``settings.json`` in the service user's home, else this user's."""
    return _home_of(user) / ".config" / "spark-pulse" / "settings.json"


class SettingsFileError(RuntimeError):
    """A settings.json this module will not overwrite."""


def read_control_only(user: str | None) -> bool:
    """Whether the service user's settings.json says ``control_plane.agent: off``.

    Read with config's own parser, so every spelling it accepts means the same
    here. A missing or unreadable file is not control-only.
    """
    import json

    from spark_pulse.config import parse_control_agent

    try:
        data = json.loads(_settings_path(user).read_text())
    except (OSError, ValueError):
        return False
    block = data.get("control_plane") if isinstance(data, dict) else None
    agent = block.get("agent") if isinstance(block, dict) else None
    return parse_control_agent(agent) == "off"


def persist_control_only(user: str | None, on: bool) -> None:
    """Write (or clear) ``control_plane.agent`` in the service user's settings.json.

    Starts from an empty document only when the file does not exist. A file
    that cannot be read or parsed raises :class:`SettingsFileError` naming it,
    because rewriting it would discard every other setting. The write is
    atomic (temp file, ``os.replace``), keeping an existing file's mode and
    owner; a new one is 0600 and the service user's, as are any directories
    this had to create.
    """
    import json
    import tempfile

    path = _settings_path(user)
    if path.is_symlink():
        path = path.resolve()  # replace the target, never the link
    existing = None
    try:
        text = path.read_text()
    except FileNotFoundError:
        data: Any = {}
    except OSError as exc:
        raise SettingsFileError(f"cannot read {path}: {exc}") from exc
    else:
        existing = path.stat()
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise SettingsFileError(
                f"{path} is not valid JSON ({exc}); fix or remove it, then retry"
            ) from exc
        if not isinstance(data, dict):
            raise SettingsFileError(
                f"{path} does not hold a JSON object; fix or remove it, then retry"
            )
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
    owner: tuple[int, int] | None = None
    if existing is not None:
        owner = (existing.st_uid, existing.st_gid)
    elif user:
        try:
            import pwd

            entry = pwd.getpwnam(user)
            owner = (entry.pw_uid, entry.pw_gid)
        except (ImportError, KeyError):
            owner = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".settings-")
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(data, indent=2))
            os.chmod(tmp, (existing.st_mode & 0o777) if existing else 0o600)
            if owner is not None:
                try:
                    for made in created:
                        os.chown(made, *owner)
                    os.chown(tmp, *owner)
                except PermissionError:
                    pass
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise SettingsFileError(f"cannot write {path}: {exc}") from exc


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


ROLE_ENV = "SPARK_PULSE_ROLE"
ROLES = ("both", "control", "agent")
#: What an agent-only install leaves: the agent's own user unit (the agent's
#: ``render::UNIT_NAME``), which ``status`` looks for when no env file says.
AGENT_UNIT_NAME = "spark-pulse-agent.service"


#: The env keys a control-plane role owns; a reinstall without ``--role`` keeps them.
ROLE_ENV_KEYS = (
    ROLE_ENV,
    "SPARK_PULSE_DATABASE_URL",
    "SPARK_PULSE_CLUSTER_KEY_FILE",
    "SPARK_PULSE_ADVERTISE_URL",
    "SPARK_PULSE_REPLICA",
)
#: What systemd's ``EnvironmentFile=`` would split, expand or strip.
_NEEDS_QUOTES = set(" \t\"'\\#;$")


def render_env_line(key: str, value: str) -> str:
    """``KEY=value`` for ``EnvironmentFile=``.

    A value with whitespace, a quote, a backslash or a comment character is
    written in double quotes with ``\\`` and ``\"`` escaped, which is how
    systemd reads it back; a newline is refused (it would start another line).
    """
    if "\n" in value or "\r" in value or "\0" in value:
        raise ValueError(f"{key} may not contain a newline")
    if value and not (_NEEDS_QUOTES & set(value)):
        return f"{key}={value}\n"
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'{key}="{escaped}"\n'


def parse_env_value(raw: str) -> str:
    """A value as systemd's ``EnvironmentFile=`` reads it: surrounding
    whitespace dropped, and one pair of single quotes (literal) or double
    quotes (with backslash escapes) removed. The inverse of
    :func:`render_env_line`'s value."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        out, i, body = [], 0, raw[1:-1]
        while i < len(body):
            if body[i] == "\\" and i + 1 < len(body):
                i += 1
            out.append(body[i])
            i += 1
        return "".join(out)
    return raw


def _ends_in_continuation(physical: str) -> bool:
    body = physical.rstrip("\r\n")
    return (len(body) - len(body.rstrip("\\"))) % 2 == 1


def _logical_lines(text: str) -> list[list[str]]:
    """``text`` as systemd reads it: physical lines (kept as written) grouped
    into the logical lines that a trailing backslash joins."""
    groups: list[list[str]] = []
    current: list[str] = []
    for physical in text.splitlines(keepends=True):
        current.append(physical)
        if not _ends_in_continuation(physical):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    return groups


def _joined(group: list[str]) -> str:
    """One logical line, its continuations joined."""
    parts = []
    for physical in group:
        body = physical.rstrip("\r\n")
        parts.append(body[:-1] if _ends_in_continuation(physical) else body)
    return "".join(parts)


def read_env_values(scope: ServiceScope = "system") -> dict[str, str]:
    """The role's own keys from this scope's env file; ``{}`` when it has none."""
    try:
        text = _get_env_file(scope).read_text()
    except OSError:
        return {}
    return {k: v for k, v in env_values(text).items() if k in ROLE_ENV_KEYS}


def _same_path(a: str, b: str) -> bool:
    """Equal absolute paths after ``normpath``. systemd's ``EnvironmentFile``
    expands neither ``~`` nor a relative path, so one is never a match."""
    if not (os.path.isabs(a) and os.path.isabs(b)):
        return False
    return os.path.normpath(a) == os.path.normpath(b)


def point_cluster_key(old: str, new: str) -> tuple[list[Path], list[Path], list[Path]]:
    """Point ``SPARK_PULSE_CLUSTER_KEY_FILE`` in the env files at ``new`` (#442).

    Only a line whose value resolves to the same path as ``old`` is rewritten.
    Returns ``(changed, failed, unmatched)``: a file this user may not write is
    reported, never forced, and a file that sets the variable to something
    else, a relative one and one starting with ``~`` included (systemd expands
    neither), is listed so the operator can say where it points.
    """
    changed: list[Path] = []
    failed: list[Path] = []
    unmatched: list[Path] = []
    for scope in ("system", "user"):
        path = _get_env_file(scope)
        try:
            lines = path.read_text().splitlines(keepends=True)
        except OSError:
            continue
        out, hit, other = [], False, False
        for line in lines:
            key, _, value = line.partition("=")
            named = key.strip() == "SPARK_PULSE_CLUSTER_KEY_FILE"
            if named and _same_path(parse_env_value(value), old):
                out.append(render_env_line(key.strip(), new))
                hit = True
            else:
                other = other or named
                out.append(line)
        if not hit:
            if other:
                unmatched.append(path)
            continue
        try:
            _write_env_file(path, "".join(out), private=True, system=scope == "system")
            changed.append(path)
        except OSError:
            failed.append(path)
    return changed, failed, unmatched


def _env_mode(old_mode: int | None, *, private: bool, system: bool) -> int:
    """The mode the env file ends up with: 0600 when it holds a secret and for
    a user-scope file, else 0644, and never looser than the file it replaces."""
    wanted = 0o600 if private or not system else 0o644
    return wanted if old_mode is None else old_mode & wanted


def _stage(
    path: Path, text: str, mode: int, owner: tuple[int, int] | None = None
) -> Path:
    """Write ``text`` to a temporary file beside ``path`` with its final mode
    and owner, fsynced, ready for ``os.replace``. Nothing at ``path`` changes."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as handle:
            if owner is not None:
                try:
                    os.fchown(handle.fileno(), *owner)
                except (PermissionError, AttributeError):
                    pass  # not root: the file is ours, as a new one would be
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


def _real(path: Path) -> Path:
    """``path`` with symlinks resolved: a link is replaced through, never by a
    regular file."""
    return Path(os.path.realpath(path))


def env_backup_path(scope: ServiceScope) -> Path:
    """Where the previous env file is kept when a role change removes keys."""
    target = _real(_get_env_file(scope))
    return target.with_name(target.name + ".bak")


def _owner_of(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_uid, info.st_gid


def _write_env_file(path: Path, content: str, *, private: bool, system: bool) -> None:
    """Replace one env file atomically, with its owner kept and its mode never
    looser than it was (see :func:`_env_mode`)."""
    path = _real(path)
    try:
        old_mode: int | None = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        old_mode = None
    mode = _env_mode(old_mode, private=private, system=system)
    os.replace(_stage(path, content, mode, _owner_of(path)), path)


# ── What a reinstall keeps ────────────────────────────────────────────────────

#: The env-file keys the installer writes itself. Every other line of the file
#: is the operator's and is carried over untouched.
OWNED_ENV_KEYS = frozenset({"WEBUI_PORT", "SPARK_PULSE_CONTROL_AGENT", *ROLE_ENV_KEYS})


def _env_key(line: str) -> str | None:
    """The key a line sets, or ``None`` for a blank line, a comment or text
    without ``=``."""
    text = line.strip()
    if not text or text[0] in "#;" or "=" not in text:
        return None
    return text.partition("=")[0].strip()


def merge_env(
    old: str, updates: dict[str, str | None]
) -> tuple[str, list[str], list[str]]:
    """``old`` with the keys in ``updates`` set, nothing else touched.

    ``updates`` maps a key to its rendered line (``KEY=value`` and a newline),
    or to ``None`` to remove it. A key that is not in ``updates`` is left
    exactly as it is, owned or not. A key already in the file is replaced where
    it stands (a repeat of it is dropped, and so are its continuation lines);
    one that is not is appended in ``updates`` order. Comments, blank lines and
    order stay. Returns the new text, the names of the operator's own keys
    carried over, and the names removed.
    """
    out: list[str] = []
    written: set[str] = set()
    kept: list[str] = []
    removed: list[str] = []
    for group in _logical_lines(old):
        key = _env_key(_joined(group))
        if key in updates:
            rendered = updates[key]
            if rendered is None:
                if key not in removed:
                    removed.append(key)
            elif key not in written:
                out.append(rendered)
                written.add(key)
            continue
        if key is not None and key not in OWNED_ENV_KEYS and key not in kept:
            kept.append(key)
        text = "".join(group)
        out.append(text if text.endswith("\n") else text + "\n")
    for key, rendered in updates.items():
        if rendered is not None and key not in written:
            out.append(rendered)
    return "".join(out), kept, removed


def _env_updates(
    port: int,
    control_only: bool,
    env_extra: dict[str, str] | None,
    role_changed: bool = False,
) -> dict[str, str | None]:
    """What an install sets in the env file.

    The role keys (database, cluster key, advertise address, replica marker,
    role) are carried over whenever this install does not set them: a plain
    reinstall must not take a PostgreSQL service back to SQLite. They are
    removed only when a flag explicitly changed the role (``role_changed``).
    """
    updates: dict[str, str | None] = {"WEBUI_PORT": ENV_TEMPLATE.format(port=port)}
    if control_only:
        # The EnvironmentFile is read after Environment=, so it is the file that
        # has to say it for a hand-edited unit or a later reinstall to agree.
        updates["SPARK_PULSE_CONTROL_AGENT"] = "SPARK_PULSE_CONTROL_AGENT=off\n"
    elif role_changed:
        updates["SPARK_PULSE_CONTROL_AGENT"] = None
    for key, value in (env_extra or {}).items():
        updates[key] = render_env_line(key, value)
    if role_changed:
        for key in ROLE_ENV_KEYS:
            updates.setdefault(key, None)
    return updates


class EnvFileUnreadable(RuntimeError):
    """The environment file exists and cannot be read; it is never treated as
    empty, because writing over it would lose the operator's lines."""


def read_env_text(scope: ServiceScope = "system") -> tuple[str, int | None]:
    """``(text, mode)`` of this scope's env file; ``("", None)`` only when it
    does not exist. Any other failure raises :class:`EnvFileUnreadable`."""
    path = _get_env_file(scope)
    try:
        return path.read_text(), stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return "", None
    except (OSError, UnicodeDecodeError) as exc:
        raise EnvFileUnreadable(
            f"{path} cannot be read ({getattr(exc, 'strerror', None) or exc}); "
            "nothing was changed. Fix its permissions or move it aside, then "
            "run this again."
        ) from exc


def kept_env_names(scope: ServiceScope = "system") -> list[str]:
    """The operator's own keys in the installed env file (names, never values)."""
    return merge_env(read_env_text(scope)[0], {})[1]


def planned_env(
    scope: ServiceScope,
    port: int,
    control_only: bool,
    env_extra: dict[str, str] | None,
    role_changed: bool = False,
) -> tuple[str, list[str]]:
    """``(the env file a (re)install would write, the names it removes)``."""
    old, _mode = read_env_text(scope)
    text, _kept, removed = merge_env(
        old, _env_updates(port, control_only, env_extra, role_changed)
    )
    return text, removed


def env_values(text: str) -> dict[str, str]:
    """``KEY -> value`` for every assignment in env-file ``text``, read the way
    systemd reads it (comments, quotes, continued lines; the last one wins)."""
    values: dict[str, str] = {}
    for group in _logical_lines(text):
        line = _joined(group)
        key = _env_key(line)
        if key:
            values[key] = parse_env_value(line.partition("=")[2])
    return values


def bind_problem(
    host: str, scope: ServiceScope, user: str | None, env_text: str
) -> tuple[str | None, str | None]:
    """``(refusal, warning)`` for a service bound to ``host``.

    ``refusal`` is why the service would not start, by ``config.bind_refusal``'s
    rule, asked about the service as it will run: ``SPARK_PULSE_AUTH_ENABLED``
    and ``SPARK_PULSE_ALLOW_INSECURE_BIND`` from the merged env file, else the
    service user's settings.json for ``auth_enabled``. Not this shell's
    environment. When the service uses a shared database, sign-in may be set
    there, which this cannot read: then it warns and does not refuse.
    """
    import json

    from spark_pulse import config as config_module

    values = env_values(env_text)
    allow = values.get(config_module.ALLOW_INSECURE_BIND_ENV)
    raw = values.get("SPARK_PULSE_AUTH_ENABLED")
    settings: dict[str, Any] = {}
    try:
        loaded = json.loads(_settings_path(user).read_text())
        settings = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError, SettingsFileError):
        pass
    if raw is None:
        raw = settings.get("auth_enabled")
    # An unrecognised value counts as on, as it does in the service.
    auth = config_module.parse_flag("" if raw is None else str(raw)) is not False
    refusal = config_module.bind_refusal(host, auth_enabled=auth, allow_insecure=allow)
    uses_database = bool(
        values.get("SPARK_PULSE_DATABASE_URL") or settings.get("database_url")
    )
    if refusal and uses_database and raw is None:
        return None, (
            "this service uses a shared database, where sign-in may be turned on; "
            "that could not be checked here. If it is off, the service will "
            f"refuse to start on {host} unless "
            f"{config_module.ALLOW_INSECURE_BIND_ENV}=1 is in its environment file."
        )
    return refusal, None


#: Every unit a released version wrote, as it wrote it, so a reinstall reads
#: them all as this installer's own; the current templates are at the top of
#: this module. The first release ran ``{venv_bin}/uvicorn``; later ones
#: ``python -m uvicorn``, with ``NoNewPrivileges`` until the memory operations
#: needed sudo, and the bind-host line from the middle of that range.
_RELEASED_UNITS = (
    """\
[Unit]
Description=Spark Pulse Web UI
After=network.target docker.service
Requires=docker.service

[Service]
Type=simple
User={user}
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
ExecStart={venv_bin}/uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
ProtectSystem=full
ReadWritePaths={data_dir}
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
""",
    """\
[Unit]
Description=Spark Pulse Web UI
After=network.target docker.service
Requires=docker.service

[Service]
Type=simple
User={user}
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
ProtectSystem=full
ReadWritePaths={data_dir}
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
""",
    """\
[Unit]
Description=Spark Pulse Web UI
After=network.target docker.service

[Service]
Type=simple
WorkingDirectory={work_dir}
EnvironmentFile={env_file}
ExecStart={python_exe} -m uvicorn spark_pulse.app:app --host {host} --port {port} --workers 1
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal
ProtectSystem=full
ReadWritePaths={data_dir}
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
""",
    """\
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
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
""",
    """\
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
ProtectSystem=full
ReadWritePaths={data_dir}
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
""",
    """\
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
""",
    """\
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
""",
)

_UNIT_FIELDS = (
    "user",
    "work_dir",
    "env_file",
    "host",
    "port",
    "data_dir",
    "python_exe",
    "venv_bin",
)


def render_released_unit(template: str, **overrides: Any) -> str:
    """One of :data:`_RELEASED_UNITS` filled in (for tests)."""
    values: dict[str, Any] = {
        "user": "alice",
        "work_dir": "/w",
        "env_file": "/e.env",
        "host": "127.0.0.1",
        "port": 8100,
        "data_dir": "/d",
        "python_exe": "/venv/bin/python",
        "venv_bin": "/venv/bin",
    }
    values.update(overrides)
    return template.format(**values)


def _unit_templates() -> list[str]:
    """Every unit shape any release wrote, the current ones with
    ``control_only`` both ways, placeholders left in."""
    shapes = list(_RELEASED_UNITS)
    for template in (_SYSTEM_SERVICE_TEMPLATE, _USER_SERVICE_TEMPLATE):
        for control_only in (False, True):
            shapes.append(
                template.format(
                    **{name: f"{{{name}}}" for name in _UNIT_FIELDS},
                    docker_after="" if control_only else " docker.service",
                    docker_requires="" if control_only else "Requires=docker.service\n",
                    control_env=(
                        "Environment=SPARK_PULSE_CONTROL_AGENT=off\n"
                        if control_only
                        else ""
                    ),
                )
            )
    return shapes


def _template_line_patterns() -> list[re.Pattern[str]]:
    """One pattern per line any release's unit can contain."""
    shape = {"host": r"\S+", "port": r"\d+"}
    patterns: dict[str, re.Pattern[str]] = {}
    for template in _unit_templates():
        marked = template
        for name in _UNIT_FIELDS:
            marked = marked.replace(f"{{{name}}}", f"@@{name}@@")
        for line in marked.splitlines():
            if not line.strip():
                continue
            pattern = re.escape(line)
            for name in _UNIT_FIELDS:
                pattern = pattern.replace(f"@@{name}@@", shape.get(name, ".+"))
            patterns.setdefault(pattern, re.compile(f"^{pattern}$"))
    return list(patterns.values())


def _describe_line(line: str) -> str:
    """A unit line for a message: its directive, and for ``Environment=`` the
    variable's name. Never a value."""
    directive, equals, rest = line.strip().partition("=")
    if directive == "Environment" and rest.strip():
        name = rest.lstrip("\"' ").partition("=")[0].strip()
        return f"Environment={name}=<value not shown>"
    return f"{directive}=<not shown>" if equals else directive[:40]


_EXEC_RE = re.compile(r"^ExecStart=.*\s--host\s+(\S+)\s+--port\s+(\d+)(?:\s|$)")
_BIND_ENV_RE = re.compile(r"^Environment=SPARK_PULSE_BIND_HOST=(\S+)$")
_USER_RE = re.compile(r"^User=(\S+)$")


class InstalledUnit(NamedTuple):
    """What a reinstall reads back from the installed unit."""

    host: str
    port: int
    user: str | None


def installed_bind(
    scope: ServiceScope = "system",
) -> tuple[InstalledUnit | None, str | None]:
    """``(unit, None)`` read from the installed unit, ``(None, None)`` when
    there is none, or ``(None, reason)`` when there is one this installer
    cannot read back with certainty.

    "With certainty" means every line is one that some release's template
    wrote and the two places that name the host agree. A line this installer
    has never written is reported and nothing is taken from the unit: guessing
    which of its lines mattered is how a bind address changes without anyone
    saying so.
    """
    path = _get_unit_dir(scope) / SERVICE_NAME
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{path} cannot be read ({exc.strerror or exc})"
    patterns = _template_line_patterns()
    host = port = bind_env = user = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not any(p.match(line) for p in patterns):
            return None, (
                f"{path} has a line this installer has never written "
                f"({_describe_line(line)})"
            )
        match = _EXEC_RE.match(line)
        if match:
            host, port = match.group(1), int(match.group(2))
        env = _BIND_ENV_RE.match(line)
        if env:
            bind_env = env.group(1)
        who = _USER_RE.match(line)
        if who:
            user = who.group(1)
    if host is None or port is None:
        return None, f"{path} has no ExecStart with --host and --port"
    if bind_env is not None and bind_env != host:
        return None, f"{path} names two different bind hosts ({bind_env}, {host})"
    return InstalledUnit(host, port, user), None


def read_role(scope: ServiceScope = "system") -> str:
    """The role this machine was installed as, read from the env file.

    ``both`` writes no role line (its env file is the one it always was), so an
    env file without one is ``both``. The requested scope's env file answers
    alone; the other scope's is read only when the requested one does not
    exist, so ``status --user`` never prints a role from a leftover system
    file beside the user unit's state. With no env file at all, an agent unit
    in the user's systemd directory is ``agent``; otherwise ``both``.
    """
    for candidate in dict.fromkeys((scope, "system", "user")):
        try:
            text = _get_env_file(candidate).read_text()
        except OSError:
            continue
        for line in text.splitlines():
            key, _, value = line.partition("=")
            if key.strip() == ROLE_ENV and parse_env_value(value) in ROLES:
                return parse_env_value(value)
        return "both"
    agent_unit = Path.home() / ".config" / "systemd" / "user" / AGENT_UNIT_NAME
    return "agent" if agent_unit.exists() else "both"


def _restore_env(path: Path, old: str, old_mode: int | None, cause: BaseException):
    """Put the env file back as it was after the unit could not be replaced.

    Sets ``cause.files_unchanged`` false when even that failed, so the message
    says the env file was left changed.
    """
    back: Path | None = None
    try:
        if old_mode is None:
            path.unlink(missing_ok=True)
        else:
            back = _stage(path, old, old_mode, _owner_of(path))
            os.replace(back, path)
    except BaseException:  # noqa: BLE001
        if back is not None:
            back.unlink(missing_ok=True)
        cause.files_unchanged = False  # type: ignore[attr-defined]


def install_systemd(
    host: str = "127.0.0.1",
    port: int = 8100,
    user: str | None = None,
    start: bool = True,
    scope: ServiceScope = "system",
    control_only: bool = False,
    env_extra: dict[str, str] | None = None,
    role_changed: bool = False,
) -> list[str]:
    """Install the systemd service unit file and environment file.

    ``role_changed`` is true when a flag explicitly set the role: only then are
    the role keys the install does not set (database, cluster key, ...) removed
    from the env file; otherwise they stay. Both files are replaced atomically
    or neither is: on failure ``exc.files_unchanged`` says which.

    ``env_extra`` is written to the env file after the port (a control-plane
    role's database, cluster key and advertise address); a database URL can
    carry a password, so it makes the file 0600.

    A system-scope install also writes the control node's agent the same three
    sudoers drop-ins (fabric, memory, node clean-ups) a peer's install writes
    (:func:`spark_pulse.agent.bootstrap.write_agent_dropins`), validated with
    ``visudo`` before they are moved into place. A user-scope install has no
    root to write them, and says which features that costs; a control-only
    install runs no agent here, so it writes none. Returns what the operator
    should be told: one line per drop-in not installed, or per feature a
    user-scope install cannot offer.
    """
    if user is None:
        user = default_service_user()

    package_dir = _get_package_dir()
    work_dir = _get_service_dir(scope)
    data_dir = package_dir / "data"
    env_file = _get_env_file(scope)
    unit_dir = _get_unit_dir(scope)

    if scope == "user":
        unit_dir.mkdir(parents=True, exist_ok=True)
        env_file.parent.mkdir(parents=True, exist_ok=True)

    work_dir.mkdir(parents=True, exist_ok=True)

    # Both files are prepared (written beside their targets, fsynced, with
    # their final mode and owner) before either is replaced, so a full disk or
    # a read-only directory leaves what was there as it was. A reinstall merges
    # into the env file: the installer's own keys are set in place and every
    # other line stays as the operator left it.
    old_env, old_mode = read_env_text(scope)
    env_content, _kept, removed = merge_env(
        old_env, _env_updates(port, control_only, env_extra, role_changed)
    )
    env_target = _real(env_file)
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
    service_file = _real(unit_dir / SERVICE_NAME)
    env_mode = _env_mode(
        old_mode,
        # A database URL can carry a password; a kept line may be a secret.
        private="SPARK_PULSE_DATABASE_URL" in env_values(env_content),
        system=scope == "system",
    )
    try:
        old_unit_mode = stat.S_IMODE(service_file.stat().st_mode)
    except OSError:
        old_unit_mode = None
    unit_mode = 0o644 if old_unit_mode is None else old_unit_mode & 0o644
    staged: list[Path] = []
    try:
        if removed and old_mode is not None:
            # Keys are about to go: the file as it was stays beside it, with its
            # mode and owner, since it may hold the only copy of a secret.
            bak = env_target.with_name(env_target.name + ".bak")
            bak_tmp = _stage(bak, old_env, old_mode, _owner_of(env_target))
            staged.append(bak_tmp)
            os.replace(bak_tmp, bak)
        env_tmp = _stage(env_target, env_content, env_mode, _owner_of(env_target))
        staged.append(env_tmp)
        unit_tmp = _stage(
            service_file, service_content, unit_mode, _owner_of(service_file)
        )
        staged.append(unit_tmp)
        os.replace(env_tmp, env_target)
        try:
            os.replace(unit_tmp, service_file)
        except BaseException as exc:
            _restore_env(env_target, old_env, old_mode, exc)
            raise
    except BaseException as exc:
        for leftover in staged:
            leftover.unlink(missing_ok=True)
        if not hasattr(exc, "files_unchanged"):
            exc.files_unchanged = True  # type: ignore[attr-defined]
        raise

    # Reload systemd and enable
    _run_cmd(_systemctl_cmd(["daemon-reload"], scope=scope))
    _run_cmd(_systemctl_cmd(["enable", SERVICE_NAME], scope=scope))

    notes = [] if control_only else _agent_privilege_notes(user, scope)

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


def uninstall_systemd(scope: ServiceScope = "system") -> list[str]:
    """Remove the systemd service unit and env file, and (system scope) the
    sudoers drop-ins this install recorded writing. Returns a note for each
    drop-in that could not be removed or was left because it is not ours."""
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

        return [
            f"Left {r.path}: {r.reason}"
            for r in bootstrap.remove_agent_dropins()
            if not r.written
        ]
    return []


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


def get_agent_status() -> str:
    """The agent-only install's user unit: ``active``, ``inactive``, ``failed``…"""
    try:
        out = _run_cmd(
            _systemctl_cmd(["is-active", AGENT_UNIT_NAME], scope="user"), check=False
        ).stdout.strip()
    except FileNotFoundError:
        return "not-installed"
    return out or "not installed"
