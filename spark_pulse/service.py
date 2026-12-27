"""Systemd service management for spark-pulse."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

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
    """The service user when none is named: the invoking user, else ``spark``."""
    return os.environ.get("USER", "spark")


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
    """The inverse of :func:`render_env_line`'s value."""
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        out, i, body = [], 0, raw[1:-1]
        while i < len(body):
            if body[i] == "\\" and i + 1 < len(body):
                i += 1
            out.append(body[i])
            i += 1
        return "".join(out)
    return raw


def read_env_values(scope: ServiceScope = "system") -> dict[str, str]:
    """The role's own keys from this scope's env file; ``{}`` when it has none."""
    try:
        text = _get_env_file(scope).read_text()
    except OSError:
        return {}
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ROLE_ENV_KEYS:
            found[key.strip()] = parse_env_value(value)
    return found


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


def _write_env_file(path: Path, content: str, *, private: bool, system: bool) -> None:
    """Write the env file and set its mode explicitly, whatever it was before.

    0600 when it holds a secret (a database URL) and for a user-scope file;
    0644 for a system file without one. Created 0600, so it is never readable
    before the mode is set.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        os.fchmod(handle.fileno(), 0o600 if private or not system else 0o644)
        handle.write(content)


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


def merge_env(old: str, updates: dict[str, str | None]) -> tuple[str, list[str]]:
    """``old`` with the installer's keys set from ``updates``, nothing else touched.

    ``updates`` maps an owned key to its rendered line (``KEY=value\n``), or to
    ``None`` when the install no longer sets it. A key already in the file is
    replaced where it stands (a repeat of it is dropped); one that is not is
    appended in ``updates`` order. Comments, blank lines, order and every other
    line stay exactly as they were. Returns the new text and the names of the
    operator's own keys it carried over.
    """
    out: list[str] = []
    written: set[str] = set()
    kept: list[str] = []
    for line in old.splitlines(keepends=True):
        key = _env_key(line)
        if key in OWNED_ENV_KEYS:
            rendered = updates.get(key)
            if rendered is not None and key not in written:
                out.append(rendered)
                written.add(key)
            continue
        if key is not None and key not in kept:
            kept.append(key)
        out.append(line if line.endswith("\n") else line + "\n")
    for key, rendered in updates.items():
        if rendered is not None and key not in written:
            out.append(rendered)
    return "".join(out), kept


def _env_updates(
    port: int, control_only: bool, env_extra: dict[str, str] | None
) -> dict[str, str | None]:
    updates: dict[str, str | None] = {key: None for key in OWNED_ENV_KEYS}
    updates["WEBUI_PORT"] = ENV_TEMPLATE.format(port=port)
    if control_only:
        # The EnvironmentFile is read after Environment=, so it is the file that
        # has to say it for a hand-edited unit or a later reinstall to agree.
        updates["SPARK_PULSE_CONTROL_AGENT"] = "SPARK_PULSE_CONTROL_AGENT=off\n"
    for key, value in (env_extra or {}).items():
        updates[key] = render_env_line(key, value)
    # Written in the order a first install always used: port, then the rest.
    order = ["WEBUI_PORT", "SPARK_PULSE_CONTROL_AGENT", *(env_extra or {})]
    return {k: updates[k] for k in dict.fromkeys([*order, *updates])}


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
) -> str:
    """The env file a (re)install would write, as the service will read it."""
    old, _mode = read_env_text(scope)
    return merge_env(old, _env_updates(port, control_only, env_extra))[0]


def env_values(text: str) -> dict[str, str]:
    """``KEY -> value`` for every assignment in env-file ``text`` (last wins)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key = _env_key(line)
        if key:
            values[key] = parse_env_value(line.partition("=")[2])
    return values


def bind_problem(
    host: str, scope: ServiceScope, user: str | None, env_text: str
) -> str | None:
    """Why a service bound to ``host`` would refuse to start, or ``None``.

    The rule is ``config.bind_refusal``'s, asked about the service as it will
    run: ``SPARK_PULSE_AUTH_ENABLED`` and ``SPARK_PULSE_ALLOW_INSECURE_BIND``
    from the merged env file, else the service user's settings.json for
    ``auth_enabled``. Not this shell's environment.
    """
    import json

    from spark_pulse import config as config_module

    values = env_values(env_text)
    raw = values.get("SPARK_PULSE_AUTH_ENABLED")
    if raw is None:
        try:
            data = json.loads(_settings_path(user).read_text())
            raw = data.get("auth_enabled") if isinstance(data, dict) else None
        except (OSError, ValueError, SettingsFileError):
            raw = None
    # An unrecognised value counts as on, as it does in the service.
    auth = config_module.parse_flag("" if raw is None else str(raw)) is not False
    return config_module.bind_refusal(
        host,
        auth_enabled=auth,
        allow_insecure=values.get(config_module.ALLOW_INSECURE_BIND_ENV),
    )


def _template_line_patterns() -> list[re.Pattern[str]]:
    """One pattern per line the installer's templates can produce, both scopes,
    with and without ``control_only``."""
    names = ("user", "work_dir", "env_file", "host", "port", "data_dir", "python_exe")
    shape = {"host": r"\S+", "port": r"\d+"}
    patterns: list[re.Pattern[str]] = []
    for scope in ("system", "user"):
        for control_only in (False, True):
            template = (
                _USER_SERVICE_TEMPLATE if scope == "user" else _SYSTEM_SERVICE_TEMPLATE
            )
            text = template.format(
                **{name: f"@@{name}@@" for name in names},
                docker_after="" if control_only else " docker.service",
                docker_requires="" if control_only else "Requires=docker.service\n",
                control_env=(
                    "Environment=SPARK_PULSE_CONTROL_AGENT=off\n"
                    if control_only
                    else ""
                ),
            )
            for line in text.splitlines():
                if not line.strip():
                    continue
                pattern = re.escape(line)
                for name in names:
                    pattern = pattern.replace(f"@@{name}@@", shape.get(name, ".+"))
                patterns.append(re.compile(f"^{pattern}$"))
    return patterns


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


def installed_bind(
    scope: ServiceScope = "system",
) -> tuple[tuple[str, int] | None, str | None]:
    """``((host, port), None)`` read from the installed unit, ``(None, None)``
    when there is no unit, or ``(None, reason)`` when there is one that this
    installer cannot read back with certainty.

    "With certainty" means every line of the unit is one the installer's
    templates produce and the two places that name the host agree. A unit
    edited by hand is reported and nothing is taken from it: guessing which of
    its lines mattered is how a bind address changes without anyone saying so.
    """
    path = _get_unit_dir(scope) / SERVICE_NAME
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"{path} cannot be read ({exc.strerror or exc})"
    patterns = _template_line_patterns()
    host = port = bind_env = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not any(p.match(line) for p in patterns):
            return None, f"{path} was edited by hand (line: {_describe_line(line)})"
        match = _EXEC_RE.match(line)
        if match:
            host, port = match.group(1), int(match.group(2))
        env = _BIND_ENV_RE.match(line)
        if env:
            bind_env = env.group(1)
    if host is None or port is None:
        return None, f"{path} has no ExecStart with --host and --port"
    if bind_env is not None and bind_env != host:
        return None, f"{path} names two different bind hosts ({bind_env}, {host})"
    return (host, port), None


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


def install_systemd(
    host: str = "127.0.0.1",
    port: int = 8100,
    user: str | None = None,
    start: bool = True,
    scope: ServiceScope = "system",
    control_only: bool = False,
    env_extra: dict[str, str] | None = None,
) -> list[str]:
    """Install the systemd service unit file and environment file.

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

    # Create env file. A reinstall merges into the one there: the installer's
    # own keys are set in place and every other line stays as the operator
    # left it.
    old_env, old_mode = read_env_text(scope)
    env_content, _kept = merge_env(old_env, _env_updates(port, control_only, env_extra))
    _write_env_file(
        env_file,
        env_content,
        # Never looser than it was: a kept line may be a secret.
        private="SPARK_PULSE_DATABASE_URL" in (env_extra or {})
        or (old_mode is not None and not old_mode & 0o077),
        system=scope == "system",
    )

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
