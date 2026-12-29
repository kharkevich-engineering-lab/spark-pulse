"""CLI: `spark-pulse manage start|stop|install|uninstall|status`."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click

from spark_pulse.service import (
    SERVICE_NAME,
    install_systemd,
    installed_bind,
    env_backup_path,
    EnvFileUnreadable,
    bind_problem,
    planned_env,
    _get_env_file,
    kept_env_names,
    uninstall_systemd,
    start_server,
    stop_server,
    get_status,
    SettingsFileError,
    default_service_user,
    persist_control_only,
    read_control_only,
    read_role,
    ROLE_ENV,
    read_env_values,
    get_agent_status,
    AGENT_UNIT_NAME,
)
from spark_pulse.config import (
    config,
    assert_bind_is_safe,
    BIND_HOST_ENV,
    InsecureBindError,
    ControlAgentError,
    HaConfigError,
    assert_ha_config,
)


def _restore_env(name: str, value: str | None) -> None:
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


@click.group()
def main():
    """Spark Pulse — a control plane for NVIDIA Spark-class clusters."""
    pass


@main.command()
@click.option(
    "--host",
    "host",
    default="127.0.0.1",
    help="Bind address (default: loopback; a non-loopback bind requires auth)",
)
@click.option("--port", "port", default=config.webui_port, type=int, help="Bind port")
@click.option("--workers", "workers", default=1, type=int, help="Number of workers")
@click.option(
    "--env-file",
    "env_file",
    default=None,
    type=click.Path(),
    help="Environment file path",
)
@click.option(
    "--control-only",
    is_flag=True,
    help=(
        "Run without an agent for this machine (no GPU or Docker needed): "
        "same as SPARK_PULSE_CONTROL_AGENT=off"
    ),
)
@click.option("--dry-run", is_flag=True, help="Show command without executing")
def start(host, port, workers, env_file, control_only, dry_run):
    """Start the Spark Pulse web server."""
    if env_file:
        load_env(env_file)

    # Tell the app factory which address uvicorn will bind: it cannot see
    # uvicorn's --host itself. `create_app` refuses a non-loopback bind while
    # auth is off. Check here too so the operator gets a clean message instead
    # of a uvicorn import-time traceback.
    os.environ[BIND_HOST_ENV] = host
    if workers != 1:
        # Each worker is a process with its own agent hub and its own copy of
        # every singleton loop (#284): they would fight over the agents and the
        # records. Replicas are separate processes on PostgreSQL with a cluster
        # key, one leader at a time, never a worker count.
        click.echo(
            "Error: --workers must be 1. Several workers are several control "
            "planes on one database, each starting its own reconciler and "
            "agent hub; run replicas on PostgreSQL with a cluster key instead.",
            err=True,
        )
        sys.exit(2)
    try:
        assert_bind_is_safe(host)
    except InsecureBindError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    # The flag is part of what is validated, so it is applied first. A dry run
    # puts the environment back: it only prints.
    before = os.environ.get("SPARK_PULSE_CONTROL_AGENT")
    if control_only:
        os.environ["SPARK_PULSE_CONTROL_AGENT"] = "off"
    try:
        config.control_agent  # noqa: B018 — a typo fails here, not at first use
    except ControlAgentError as exc:
        _restore_env("SPARK_PULSE_CONTROL_AGENT", before)
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)
    try:
        assert_ha_config()
    except HaConfigError as exc:
        _restore_env("SPARK_PULSE_CONTROL_AGENT", before)
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)

    cmd = f"uvicorn spark_pulse.app:app --host {host} --port {port} --workers {workers}"

    if dry_run:
        if control_only:
            cmd = f"SPARK_PULSE_CONTROL_AGENT=off {cmd}"
        click.echo(f"Would run: {cmd}")
        _restore_env("SPARK_PULSE_CONTROL_AGENT", before)
        return

    # This interpreter's own uvicorn: a virtual environment that is not
    # activated has none on PATH, and one found there may be another's.
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "spark_pulse.app:app",
            "--host",
            host,
            "--port",
            str(port),
            "--workers",
            str(workers),
        ],
    )


@main.command()
@click.option(
    "--host",
    "host",
    default=None,
    help=(
        "Systemd service bind address (default: what the installed service has, "
        "else loopback; non-loopback requires auth)"
    ),
)
@click.option(
    "--port",
    "port",
    default=None,
    type=int,
    help="Systemd service bind port (default: what the installed service has, else 8100)",
)
@click.option(
    "--service-user",
    "service_user",
    default=None,
    help="System service Unix user (default: the invoking user)",
)
@click.option(
    "--user", "use_user", is_flag=True, help="Install a user-scoped systemd service"
)
@click.option("--no-start", is_flag=True, help="Install but don't start")
@click.option(
    "--role",
    type=click.Choice(["control", "agent", "both"]),
    default=None,
    help=(
        "What this machine is: control (the control plane, no agent, no Docker "
        "needed), agent (only a node's agent, joined with a token) or both (the "
        "control plane and this machine's own agent; the default, and what a "
        "reinstall keeps)"
    ),
)
@click.option(
    "--control-only",
    is_flag=True,
    help=(
        "Same as --role control. It is persisted as control_plane.agent in the "
        "service user's settings.json, so a plain reinstall keeps it"
    ),
)
@click.option(
    "--with-agent",
    is_flag=True,
    help="Same as --role both: run an agent for this machine again",
)
@click.option(
    "--database-url",
    default=None,
    help="control: the shared database (SPARK_PULSE_DATABASE_URL)",
)
@click.option(
    "--cluster-key-file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="control: the cluster key every replica shares (SPARK_PULSE_CLUSTER_KEY_FILE)",
)
@click.option(
    "--advertise-url",
    default=None,
    help="control: the https:// address replicas and agents reach this one at",
)
@click.option(
    "--replica",
    is_flag=True,
    help="control: one of several control planes on one database (needs the three options above)",
)
@click.option(
    "--join", "join_url", default=None, help="agent: the control plane's web URL"
)
@click.option(
    "--control", "agent_control", default=None, help="agent: HOST:PORT the agent dials"
)
@click.option(
    "--enroll-target", default=None, help="agent: HOST:PORT of the enrolment listener"
)
@click.option("--pin", default=None, help="agent: SPKI pin of the cluster CA")
@click.option(
    "--bundle-sha256",
    default=None,
    help="agent: TARGET=SHA256,... the bundles to trust",
)
@click.option(
    "--token-file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="agent: read the join token from this 0600 file",
)
@click.option(
    "--token-stdin", is_flag=True, help="agent: ask for the join token (no echo)"
)
@click.option("--token", "token_arg", hidden=True, default=None)
@click.option(
    "--sudoers", default="", help="agent: sudoers drop-ins, e.g. nmcli,memory,tuning"
)
@click.option(
    "--helper",
    "with_helper",
    is_flag=True,
    help="agent: install the privileged helper too",
)
@click.option("--name", "node_name", default="", help="agent: this node's name")
def install(
    host,
    port,
    service_user,
    use_user,
    no_start,
    role,
    control_only,
    with_agent,
    database_url,
    cluster_key_file,
    advertise_url,
    replica,
    join_url,
    agent_control,
    enroll_target,
    pin,
    bundle_sha256,
    token_file,
    token_stdin,
    token_arg,
    sudoers,
    with_helper,
    node_name,
):
    """Install this machine by role: control plane, agent only, or both."""
    if control_only and with_agent:
        click.echo(
            "Error: --control-only and --with-agent contradict each other.", err=True
        )
        sys.exit(2)
    flag_role = "control" if control_only else "both" if with_agent else None
    if role and flag_role and role != flag_role:
        click.echo(f"Error: --role {role} contradicts the other flag.", err=True)
        sys.exit(2)
    role = role or flag_role
    control_opts = {
        "--database-url": database_url,
        "--cluster-key-file": cluster_key_file,
        "--advertise-url": advertise_url,
        "--replica": replica or None,
    }
    agent_opts = {
        "--join": join_url,
        "--control": agent_control,
        "--enroll-target": enroll_target,
        "--pin": pin,
        "--bundle-sha256": bundle_sha256,
        "--token-file": token_file,
        "--token-stdin": token_stdin or None,
        "--sudoers": sudoers or None,
        "--helper": with_helper or None,
        "--name": node_name or None,
        "--token": token_arg,
    }
    if role != "control":
        stray = [flag for flag, value in control_opts.items() if value]
        if stray:
            click.echo(f"Error: {', '.join(stray)} need --role control.", err=True)
            sys.exit(2)
    if role != "agent":
        stray = [flag for flag, value in agent_opts.items() if value]
        if stray:
            click.echo(f"Error: {', '.join(stray)} need --role agent.", err=True)
            sys.exit(2)
    if role == "agent":
        ctx = click.get_current_context()
        service_opts = {
            "--host": "host",
            "--port": "port",
            "--service-user": "service_user",
            "--user": "use_user",
            "--no-start": "no_start",
        }
        given = [
            flag
            for flag, param in service_opts.items()
            if ctx.get_parameter_source(param) != click.core.ParameterSource.DEFAULT
        ]
        if given:
            click.echo(
                f"Error: {', '.join(given)} configure the control plane's service "
                "and mean nothing to --role agent (the agent installs its own "
                "user unit).",
                err=True,
            )
            sys.exit(2)
        _install_agent_role(
            join_url=join_url,
            control=agent_control,
            enroll_target=enroll_target,
            pin=pin,
            bundle_sha256=bundle_sha256,
            token_file=token_file,
            token_stdin=token_stdin,
            token_arg=token_arg,
            sudoers=sudoers,
            helper=with_helper,
            name=node_name,
        )
        return
    env_extra: dict[str, str] = {}
    if role == "control":
        if replica:
            missing = [
                flag
                for flag, value in control_opts.items()
                if flag != "--replica" and not value
            ]
            if missing:
                click.echo(
                    f"Error: --replica needs {', '.join(missing)}: replicas share "
                    "one database and one cluster key and each says where it is "
                    "reached.",
                    err=True,
                )
                sys.exit(2)
        if advertise_url and not advertise_url.lower().startswith("https://"):
            click.echo(
                f"Error: --advertise-url {advertise_url!r} must be https://.",
                err=True,
            )
            sys.exit(2)
        if cluster_key_file is not None and not cluster_key_file.is_absolute():
            click.echo("Error: --cluster-key-file must be an absolute path.", err=True)
            sys.exit(2)
        env_extra["SPARK_PULSE_ROLE"] = "control"
        if database_url:
            env_extra["SPARK_PULSE_DATABASE_URL"] = database_url
        if cluster_key_file:
            env_extra["SPARK_PULSE_CLUSTER_KEY_FILE"] = str(cluster_key_file)
        if advertise_url:
            env_extra["SPARK_PULSE_ADVERTISE_URL"] = advertise_url
        if replica:
            env_extra["SPARK_PULSE_REPLICA"] = "1"
    explicit = role is not None
    control_only = role == "control"
    scope = "user" if use_user else "system"
    host, port, service_user, reinstall, kept_parts = _resolve_bind(
        host, port, service_user, scope
    )
    # A non-loopback bind with auth off will refuse to start at runtime. A
    # first install warns, so the operator learns it now rather than from a
    # service that flaps on start; a reinstall is refused below, once the
    # environment file it would write is known.
    from spark_pulse.config import bind_is_loopback

    if not reinstall and not bind_is_loopback(host) and not config.auth_enabled:
        click.echo(
            f"Warning: binding {host} with auth disabled. The service will "
            "refuse to start unless you enable auth or set "
            "SPARK_PULSE_ALLOW_INSECURE_BIND=1 in its environment file.",
            err=True,
        )
    try:
        previous = read_control_only(service_user)
    except ControlAgentError as exc:
        if not explicit:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(2)
        # An explicit flag replaces the unreadable old value.
        previous = False
    except SettingsFileError as exc:
        if explicit:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
        previous = False  # a plain install has no persisted setting to keep
    if not explicit and previous:
        control_only = True
        click.echo("Keeping the control-only setting (control_plane.agent: off).")
    if not explicit:
        # A reinstall without --role keeps what the last one wrote: the role,
        # the database, the cluster key, the address and the replica marker.
        kept = read_env_values(scope)
        if kept.get("SPARK_PULSE_ROLE") == "control":
            env_extra = kept
            control_only = True
            click.echo("Keeping the control role and its replica settings.")
    role_to_record = False
    if control_only:
        # One source for the role: whichever way the setup came to be
        # control-only (the flag, the kept env file or an older install's
        # settings.json), the env file says so, or `status` reads it as both.
        # Said only once the file is written (below): a failed install wrote
        # nothing to claim.
        role_to_record = not explicit and ROLE_ENV not in env_extra
        env_extra[ROLE_ENV] = "control"
    removed: list[str] = []
    # The role changes only when it is named and is not the installed one (no
    # role line is the default, both). Naming the same role again keeps every key.
    installed_role = read_env_values(scope).get(ROLE_ENV, "both")
    role_changed = explicit and role != installed_role
    if reinstall:
        # The service as it will be, not this shell: the merged environment file
        # and the service user's settings. A service the start-up check would
        # refuse is not installed over one that is serving.
        try:
            merged, removed = planned_env(
                scope, port, control_only, env_extra, role_changed=role_changed
            )
        except EnvFileUnreadable as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
        refused, unchecked = bind_problem(host, scope, service_user, merged)
        if refused:
            click.echo(
                f"Error: the service would not start on {host}:{port}: {refused}\n"
                "Nothing was changed. Either turn sign-in on, or add "
                f"SPARK_PULSE_ALLOW_INSECURE_BIND=1 to {_get_env_file(scope)} "
                "and run this again. It is not added for you.",
                err=True,
            )
            sys.exit(1)
        if unchecked:
            click.echo(f"Warning: {unchecked}", err=True)
    if explicit:
        # Before anything starts: the unit reads this on its first boot, and a
        # setting that cannot be written must stop the install, not follow it.
        try:
            persist_control_only(service_user, control_only)
        except SettingsFileError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(1)
    try:
        try:
            notes = install_systemd(
                host=host,
                port=port,
                user=service_user,
                start=not no_start,
                scope=scope,
                control_only=control_only,
                **({"role_changed": True} if role_changed else {}),
                **({"env_extra": env_extra} if env_extra else {}),
            )
        except Exception as exc:
            if getattr(exc, "files_unchanged", None) is True:
                click.echo(
                    "Note: the install failed before anything was replaced; the "
                    "unit and environment files are as they were.",
                    err=True,
                )
            elif getattr(exc, "files_unchanged", None) is False:
                click.echo(
                    "Note: the unit could not be replaced and the environment "
                    "file could not be put back: it has been rewritten. Check "
                    "it, then run 'spark-pulse install' again.",
                    err=True,
                )
            else:
                click.echo(
                    "Note: the install failed part-way; the unit and environment "
                    "files may already be written (a systemctl step may have "
                    "failed). Run 'spark-pulse install' again or 'spark-pulse "
                    "uninstall' to clean up.",
                    err=True,
                )
            if explicit and previous != control_only:
                # Only the setting is put back as it was; the files are not.
                try:
                    persist_control_only(service_user, previous)
                except SettingsFileError as exc:
                    click.echo(f"Warning: {exc}", err=True)
            raise
        click.echo(f"Installed systemd service '{SERVICE_NAME}'.")
        if kept_parts:
            click.echo(f"Kept from the installed service: {', '.join(kept_parts)}.")
        if removed:
            click.echo(
                "Removed from the environment file (the role changed): "
                f"{', '.join(removed)}. The previous file is kept as "
                f"{env_backup_path(scope)}."
            )
        if role_to_record:
            click.echo("Recorded the control role in the environment file.")
        for note in notes or ():
            click.echo(note, err=True)
        if no_start:
            click.echo(
                "Service installed but not started. Run 'spark-pulse start-service' to start."
            )
        else:
            click.echo("Service started.")
        if use_user:
            click.echo(
                "User unit installed. To start at boot without login session, run: loginctl enable-linger $USER"
            )
    except PermissionError:
        if use_user:
            click.echo(
                "Error: unable to write user systemd files. Check ~/.config permissions.",
                err=True,
            )
        else:
            click.echo(
                "Error: systemd installation requires root/sudo privileges.", err=True
            )
        sys.exit(1)


def _resolve_bind(host, port, user, scope) -> tuple[str, int, str, bool, list[str]]:
    """``(host, port, user, reinstall, what was kept)`` for a (re)install.

    ``--host``, ``--port`` and ``--service-user`` win when given. Otherwise a
    reinstall keeps what the installed unit has, if it is a unit some release
    of this installer wrote and can read back. A unit it cannot read back is
    named, nothing is taken from it, and unless both ``--host`` and ``--port``
    are given the command stops with nothing changed rather than move the
    service to a guessed address.
    """
    try:
        unit, problem = installed_bind(scope)
        names = kept_env_names(scope)
    except EnvFileUnreadable as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if problem:
        if host is None or port is None:
            click.echo(
                f"Error: {problem}. It cannot be read back with certainty, so "
                "nothing was changed. Run the install again with both --host and "
                "--port to say where the service should listen.",
                err=True,
            )
            sys.exit(2)
        click.echo(f"Note: {problem}; nothing is kept from it.", err=True)
    kept = []
    if host is None:
        host = unit.host if unit else "127.0.0.1"
        if unit:
            kept.append(f"host {host}")
    if port is None:
        port = unit.port if unit else config.webui_port
        if unit:
            kept.append(f"port {port}")
    if user is None:
        user = (unit.user if unit and unit.user else None) or default_service_user()
        if unit and unit.user:
            kept.append(f"user {user}")
    if names:
        kept.append(
            f"{len(names)} other line{'s' if len(names) != 1 else ''} "
            f"({', '.join(names)})"
        )
    return host, port, user, unit is not None or bool(problem), kept


def _install_agent_role(
    *,
    join_url,
    control,
    enroll_target,
    pin,
    bundle_sha256,
    token_file,
    token_stdin,
    token_arg,
    sudoers,
    helper,
    name,
) -> None:
    """``--role agent``: run the packaged agent's own ``install --join``.

    No second install path: the agent binary this package ships lays itself out,
    enrols and starts its unit (#359). This only picks the binary for this
    machine and passes the operator's enrolment arguments through.
    """
    import platform
    import shutil
    import subprocess
    import tempfile

    from spark_pulse.agent import helper_agent
    from spark_pulse.agent.bundle import (
        MissingAgentBinary,
        agent_binary,
        target_for_machine,
    )

    if token_arg is not None:
        click.echo(
            "Error: a token on the command line is visible in ps. Use --token-file, "
            "--token-stdin or SPARK_PULSE_JOIN_TOKEN.",
            err=True,
        )
        sys.exit(2)
    if not (token_file or token_stdin or os.environ.get("SPARK_PULSE_JOIN_TOKEN")):
        click.echo(
            "Error: --role agent needs a join token: --token-file, --token-stdin "
            "or SPARK_PULSE_JOIN_TOKEN. Mint one with 'spark-pulse node join-token'.",
            err=True,
        )
        sys.exit(2)
    required = {
        "--join": join_url,
        "--control": control,
        "--enroll-target": enroll_target,
        "--pin": pin,
        "--bundle-sha256": bundle_sha256,
    }
    missing = [flag for flag, value in required.items() if not value]
    if missing:
        click.echo(
            f"Error: --role agent needs {', '.join(missing)} (the join command "
            "the control plane printed carries them).",
            err=True,
        )
        sys.exit(2)
    if os.geteuid() == 0:
        click.echo(
            "Error: run this as the user the agent should run as, not as root.",
            err=True,
        )
        sys.exit(2)
    target = target_for_machine(platform.machine(), platform.system())
    if not target:
        click.echo(
            f"Error: this package ships no agent for {platform.machine()}.", err=True
        )
        sys.exit(1)
    try:
        binary = agent_binary(target)
    except MissingAgentBinary as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    base = Path.home() / ".cache" / "spark-pulse"
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="agent-install-", dir=base))
    keep_work = False
    try:
        installer = work / "spark-pulse-agent"
        shutil.copyfile(binary, installer)
        installer.chmod(0o700)
        argv = helper_agent.join_argv(
            str(installer),
            join=join_url,
            control=control,
            enroll_target=enroll_target,
            pin=pin,
            bundle_sha256=bundle_sha256,
            token_file=str(token_file) if token_file else None,
            token_stdin=token_stdin,
            sudoers=sudoers,
            helper=helper,
            name=name,
        )
        try:
            code = subprocess.run(argv, timeout=1800).returncode
        except subprocess.TimeoutExpired:
            # The child was killed, but what it started may not have been, and
            # the node may already be enrolled: its token was spent when it
            # enrolled. Keep the work directory, whose binary a survivor may
            # still be running from.
            keep_work = True
            click.echo(
                "Error: the install did not finish within 30 minutes. The node "
                "may already be enrolled: look for it on the control plane's "
                "Nodes page before running the command again. "
                f"{work} was left in place because a part of the install may "
                "still be running from it; remove it once nothing is.",
                err=True,
            )
            sys.exit(1)
        except (OSError, subprocess.SubprocessError) as exc:
            click.echo(f"Error: the install stopped: {exc}", err=True)
            sys.exit(1)
    finally:
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)
    if code != 0:
        sys.exit(code)
    click.echo("Installed this machine as an agent-only node.")


def _read_sudo_password() -> str:
    """The sudo password from stdin: asked without echo on a terminal, else
    the first line of the pipe."""
    if sys.stdin.isatty():
        import getpass

        return getpass.getpass("sudo password: ")
    return sys.stdin.readline().rstrip("\r\n")


@main.command("install-helper")
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    help="Do it (under sudo) instead of saying what would change",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Install over an existing helper, even an older or newer one, with no "
        "signature check: the compromise-recovery path"
    ),
)
@click.option(
    "--agent-user",
    default=None,
    help="The account this machine's agent runs as (default: read from its service)",
)
@click.option(
    "--binary",
    "binary",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="A helper binary to install (default: the one this package ships)",
)
@click.option(
    "--sudo-password-stdin",
    "sudo_password_stdin",
    is_flag=True,
    help=(
        "Read the sudo password from the first line of stdin, for a machine "
        "whose sudo asks for one and no terminal is attached"
    ),
)
def install_helper(apply_, force, agent_user, binary, sudo_password_stdin):
    """Install the privileged helper's root units on this machine.

    The control node is never reached over SSH. This runs the agent binary this
    package ships (``spark-pulse-agent install-helper``) with the bundle it
    ships: without --apply it reads what is installed, makes the very decision
    --apply would make (current and healthy, a downgrade, a repair) and prints
    what would change with the one command to run. With --apply the agent does
    it, under sudo. Safe to run twice: an installed, healthy, current helper is
    left alone, and a newer helper is never replaced without --force. With
    --sudo-password-stdin the sudo password is read from stdin and handed to
    the agent on its stdin, never as an argument or in a file.
    """
    import hashlib
    import platform
    import pwd
    import shlex
    import shutil
    import subprocess
    import tempfile

    from spark_pulse.agent import helper_agent
    from spark_pulse.agent.bundle import (
        MissingAgentBinary,
        build_bundle,
        bundle_binary,
        helper_binary,
        target_for_machine,
    )

    detected = helper_agent.control_agent_user()
    name = (
        agent_user
        or detected
        or os.environ.get("SUDO_USER")
        or pwd.getpwuid(os.getuid()).pw_name
    )
    if detected and name != detected:
        click.echo(
            f"Warning: this machine's agent runs as {detected!r}, not {name!r}; "
            "the helper answers exactly one agent uid.",
            err=True,
        )
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        click.echo(f"Error: there is no account named {name!r}.", err=True)
        sys.exit(1)
    if account.pw_uid == 0 and agent_user != "root":
        click.echo(
            "Error: the agent would be root, and the helper trusts exactly one agent "
            "uid. Run this as the account the agent runs as, or pass "
            "--agent-user <name> (--agent-user root only if that is really so).",
            err=True,
        )
        sys.exit(1)
    target = target_for_machine(platform.machine(), platform.system())
    if not target:
        click.echo(
            "Error: this package ships no agent for "
            f"{platform.machine() or 'an unknown architecture'}, which the helper "
            "installer runs from; nothing was installed.",
            err=True,
        )
        sys.exit(1)
    if binary is None and helper_binary(target) is None:
        click.echo(
            "Error: this package ships no helper for "
            f"{platform.machine()}; pass --binary.",
            err=True,
        )
        sys.exit(1)
    try:
        bundle = build_bundle(target=target, helper=binary)
    except (MissingAgentBinary, OSError, ValueError) as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    if bundle.helper_error:
        click.echo(f"Error: the helper is not shipped: {bundle.helper_error}", err=True)
        sys.exit(1)
    # Only --apply goes through sudo; a print-mode run needs no password.
    password = None
    if sudo_password_stdin and apply_:
        password = _read_sudo_password()
        if not password:
            click.echo("Error: no sudo password was given on stdin.", err=True)
            sys.exit(1)

    # A private directory under the operator's own cache (not /tmp, which may be
    # mounted noexec): the agent binary and the bundle it reads, removed after.
    base = Path.home() / ".cache" / "spark-pulse"
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="helper-install-", dir=base))
    try:
        installer = work / "spark-pulse-agent"
        installer.write_bytes(bundle_binary(bundle))
        installer.chmod(0o700)
        archive = work / "bundle.tar.gz"
        archive.write_bytes(bundle.data)
        archive.chmod(0o600)
        argv = helper_agent.install_argv(
            str(installer),
            agent_user=name,
            bundle=str(archive),
            bundle_sha256=hashlib.sha256(bundle.data).hexdigest(),
            force=force,
            dry_run=not apply_,
            sudo_password_stdin=password is not None,
        )
        # The password travels on the agent's stdin and nowhere else; without
        # the flag stdin is inherited, so sudo can still ask on a terminal.
        piped = {"input": password + "\n"} if password is not None else {}
        try:
            done = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                timeout=900, **piped,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            click.echo(f"Error: the install stopped: {exc}", err=True)
            sys.exit(1)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    outcome = helper_agent.outcome_of(
        helper_agent.parse_report(done.stdout),
        code=done.returncode,
        stderr=done.stderr,
    )
    status = outcome["status"]
    sha12 = outcome["sha256"][:12]

    def echo_notes() -> None:
        for note in [outcome.get("note"), *(outcome.get("notices") or ())]:
            if note:
                click.echo(f"Note: {note}")

    if status == "dry_run":
        if outcome.get("action") == "unchanged":
            click.echo("The helper is installed, current and healthy. Nothing to do.")
            return
        click.echo(
            f"Would install the helper {outcome['version'] or '(version unknown)'} "
            f"({sha12}) for {name}:"
        )
        for reason in (outcome.get("reasons") or [])[:8]:
            click.echo(f"  - {reason}")
        for note in [outcome.get("note")]:
            if note:
                click.echo(f"  ({note})")
        for notice in outcome.get("notices") or ():
            click.echo(f"Note: {notice}")
        again = ["spark-pulse", "install-helper", "--apply", "--agent-user", name]
        if force:
            again.append("--force")
        if binary is not None:
            again += ["--binary", str(binary)]
        if sudo_password_stdin:
            again.append("--sudo-password-stdin")
        click.echo("Run:")
        click.echo("  " + shlex.join(again))
        return
    if status in ("installed", "unchanged"):
        echo_notes()
        click.echo(
            "The helper is already installed and current."
            if status == "unchanged"
            else f"Installed the helper ({sha12}) and started its sockets."
        )
        return
    reason = outcome["reason"] or "the helper installer said nothing"
    if "no terminal to ask on" in reason and password is None:
        reason += "; pass --sudo-password-stdin and pipe the password in"
    click.echo(
        (
            f"Error: {reason}"
            if outcome.get("refused") or status == "skipped"
            else f"Error: the install stopped: {reason}"
        ),
        err=True,
    )
    sys.exit(1)


@main.command()
@click.option(
    "--user", "use_user", is_flag=True, help="Uninstall user-scoped systemd service"
)
def uninstall(use_user):
    """Remove the systemd service."""
    scope = "user" if use_user else "system"
    try:
        notes = uninstall_systemd(scope=scope)
        click.echo(f"Removed systemd service '{SERVICE_NAME}'.")
        for note in notes or ():
            click.echo(note, err=True)
    except PermissionError:
        if use_user:
            click.echo(
                "Error: unable to remove user systemd files. Check ~/.config permissions.",
                err=True,
            )
        else:
            click.echo(
                "Error: systemd uninstall requires root/sudo privileges.", err=True
            )
        sys.exit(1)


@main.command()
@click.option(
    "--user", "use_user", is_flag=True, help="Check user-scoped systemd service status"
)
def status(use_user):
    """Check systemd service status."""
    scope = "user" if use_user else "system"
    role = read_role(scope)
    if role != "both":
        click.echo(f"role: {role}")
    if role == "agent":
        click.echo(f"{AGENT_UNIT_NAME}: {get_agent_status()}")
        return
    status = get_status(scope=scope)
    if status == "active":
        click.echo(f"{SERVICE_NAME}: active (running)")
    elif status in ("inactive", "dead"):
        click.echo(f"{SERVICE_NAME}: inactive")
    elif status == "failed":
        click.echo(f"{SERVICE_NAME}: failed", err=True)
        sys.exit(1)
    elif status == "not-installed":
        click.echo(f"{SERVICE_NAME}: not available (systemd required)")
    else:
        click.echo(f"{SERVICE_NAME}: not installed")


@main.command()
@click.option(
    "--user", "use_user", is_flag=True, help="Stop user-scoped systemd service"
)
def stop_service(use_user):
    """Stop the systemd service."""
    scope = "user" if use_user else "system"
    stop_server(scope=scope)


@main.command()
@click.option(
    "--user", "use_user", is_flag=True, help="Start user-scoped systemd service"
)
def start_service(use_user):
    """Start the systemd service."""
    scope = "user" if use_user else "system"
    start_server(scope=scope)


@main.command()
@click.option(
    "--user", "use_user", is_flag=True, help="Restart the user-scoped systemd service"
)
@click.option("--yes", is_flag=True, help="Do not ask before upgrading")
def upgrade(use_user, yes):
    """Upgrade this control plane to the newest release, with a way back.

    Backs up the database and the settings, installs the release from PyPI
    after checking its sha256, checks the new build, and restarts the service.
    A build that fails its check is replaced by the old one before any
    restart; one that keeps failing to start is put back with the backup.
    """
    from spark_pulse.tools import self_update

    scope = "user" if use_user else "system"
    plan = self_update.plan(service=False)
    if not plan["can_upgrade"]:
        raise click.ClickException("; ".join(plan["reasons"]))
    click.echo(f"spark-pulse {plan['from']} -> {plan['to']}")
    click.echo("Download jobs and benchmarks do not survive the restart; runs do.")
    if not yes:
        click.confirm("Upgrade and restart the service?", abort=True)

    def restart():
        stop_server(scope=scope)
        start_server(scope=scope)

    state = self_update.run_now(restart)
    if state.get("state") == "failed":
        raise click.ClickException(state.get("error") or "the upgrade failed")
    click.echo(f"Installed {plan['to']} and restarted. Backup: {state.get('backup')}")


@main.command()
@click.option(
    "--url",
    envvar="SPARK_PULSE_URL",
    default=None,
    help="The control plane, e.g. http://spark-01:8100 (default: this machine).",
)
def mcp(url):
    """Serve MCP on stdio, bridged to a control plane's /mcp endpoint.

    When the control plane has sign-in on, the bridge signs in with OAuth the
    first time: it opens your browser, you approve it, and it keeps the
    tokens (refreshed as they expire) in ~/.config/spark-pulse.
    """
    from spark_pulse.config import config
    from spark_pulse.mcp_server import main as mcp_main

    mcp_main(url or f"http://127.0.0.1:{config.webui_port}")


@main.group()
def node():
    """Add and manage nodes."""


@node.command("join-token")
@click.option("--name", required=True, help="A name for the node that will join.")
@click.option(
    "--ttl",
    "ttl",
    default=900,
    show_default=True,
    type=int,
    help="Seconds the token stays valid (60 to 3600).",
)
@click.option(
    "--preapproved",
    is_flag=True,
    help="Let the node in without waiting for you to admit it.",
)
@click.option(
    "--sudoers/--no-sudoers",
    "sudoers",
    default=True,
    show_default=True,
    help="Install the doctor's sudoers drop-ins on the node (needs sudo there).",
)
@click.option(
    "--helper",
    is_flag=True,
    help="Also install the privileged helper on the node (needs sudo there).",
)
@click.option(
    "--boot",
    is_flag=True,
    help=(
        "A Mac starts the agent at boot, with nobody logged in (needs sudo "
        "there). The command carries it only to a Mac."
    ),
)
@click.option(
    "--url",
    envvar="SPARK_PULSE_URL",
    default=None,
    help="The control plane, e.g. http://spark-01:8100 (default: this machine).",
)
def join_token(name, ttl, preapproved, sudoers, helper, boot, url):
    """Mint a join token and print the command to run on the new node.

    The token is shown once. It is a credential: anyone holding it can enrol a
    machine until it expires or is used.
    """
    import httpx

    from spark_pulse.config import config

    base = (url or f"http://127.0.0.1:{config.webui_port}").rstrip("/")
    try:
        response = httpx.post(
            f"{base}/api/nodes/join-tokens",
            json={
                "name": name,
                "ttl_seconds": ttl,
                "preapproved": preapproved,
                "sudoers": sudoers,
                "helper": helper,
                "boot": boot,
            },
            timeout=30,
        )
    except httpx.HTTPError as exc:
        click.echo(f"Error: could not reach {base}: {exc}", err=True)
        sys.exit(1)
    if response.status_code == 401:
        click.echo(
            f"Error: {base} requires sign-in. Mint the token from the web UI "
            "(Nodes, Join a node) instead.",
            err=True,
        )
        sys.exit(1)
    if response.status_code != 200:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        click.echo(f"Error: {detail}", err=True)
        sys.exit(1)
    data = response.json()
    if data.get("warning"):
        click.echo(f"Warning: {data['warning']}", err=True)
    click.echo(f"Run on the new node (valid until {data['expires_at']}):")
    click.echo("")
    click.echo(data["command"])
    click.echo("")
    click.echo("It asks for the join token; paste this at the prompt:")
    click.echo("")
    click.echo(data["token"])
    click.echo("")
    click.echo(
        "The node joins as preapproved."
        if data["preapproved"]
        else "The node waits for you to admit it."
    )


def load_env(env_file: str):
    """Load environment variables from a .env file."""
    path = Path(env_file)
    if not path.exists():
        click.echo(f"Warning: env file {env_file} not found.", err=True)
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ[key.strip()] = value.strip()


# ── OCI Recipe Commands ──────────────────────────────────────────────────────


@main.group()
def recipes():
    """Manage OCI recipe collections."""
    pass


@recipes.command("validate")
@click.argument(
    "targets", nargs=-1, required=True, type=click.Path(exists=True, path_type=Path)
)
@click.option("--json", "as_json", is_flag=True, help="Output results as JSON")
def recipes_validate(targets, as_json):
    """Validate recipe files against the published schema.

    TARGETS may be recipe files or directories (scanned recursively).
    Exits non-zero when any recipe fails validation.
    """
    from spark_pulse.tools.recipe_schema import (
        validate_recipe_dir,
        validate_recipe_file,
    )

    results = []
    for target in targets:
        if target.is_dir():
            results.extend(validate_recipe_dir(target))
        else:
            results.append(validate_recipe_file(target))

    if as_json:
        import json as _json

        click.echo(_json.dumps(results, indent=2))
    else:
        if not results:
            click.echo("No recipe files found.")
        for result in results:
            if result["ok"]:
                click.echo(
                    f"  OK    {result['path']} "
                    f"(v{result['recipe_version']}, {result['name']})"
                )
            else:
                click.echo(f"  FAIL  {result['path']}")
                for err in result["errors"]:
                    where = f"{err['path']}: " if err["path"] else ""
                    click.echo(f"          {where}{err['message']}")

    failed = [r for r in results if not r["ok"]]
    if not as_json:
        click.echo(f"\n{len(results) - len(failed)} valid, {len(failed)} invalid.")
    if failed:
        sys.exit(1)


@recipes.command("list")
@click.option("--registry", "registry", default=None, help="Registry name to filter by")
@click.option("--version", "version", default=None, help="Version tag to filter by")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
@click.option("--dry-run", is_flag=True, help="Show command without executing")
def recipes_list(registry, version, as_json, dry_run):
    """List available recipe collections from OCI registries."""
    from spark_pulse.tools.oci_registry import list_collections

    try:
        collections = list_collections(registry_name=registry, version=version)
    except ValueError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        click.echo(f"Error listing collections: {exc}", err=True)
        sys.exit(1)

    if not collections:
        click.echo(
            "No collections found. Configure registries with 'spark-pulse oci add'."
        )
        return

    if as_json:
        import json

        data = [
            {
                "name": c.name,
                "version": c.version,
                "description": c.description,
                "vendor": c.vendor,
                "license": c.license,
                "recipe_count": c.recipe_count,
                "digest": c.digest,
                "registry": c.registry,
            }
            for c in collections
        ]
        click.echo(json.dumps(data, indent=2))
        return

    # Table output
    click.echo(
        f"{'Collection':<25} {'Version':<10} {'Description':<35} {'Vendor':<20} {'Recipes':>8}"
    )
    click.echo("─" * 98)
    for c in collections:
        desc = (c.description or "")[:33]
        vendor = (c.vendor or "")[:18]
        click.echo(
            f"{c.name:<25} {c.version:<10} {desc:<35} {vendor:<20} {c.recipe_count:>8}"
        )


@recipes.command("install")
@click.argument("name")
@click.option(
    "--version", "version", default=None, help="Version tag (default: latest)"
)
@click.option("--registry", "registry", default=None, help="Registry name")
@click.option("--dry-run", is_flag=True, help="Show what would be installed")
def recipes_install(name, version, registry, dry_run):
    """Install a recipe collection from an OCI registry."""
    from spark_pulse.tools.oci_registry import install_collection

    try:
        installed = install_collection(
            name=name,
            version=version or "latest",
            registry_name=registry,
            dry_run=dry_run,
        )
    except ValueError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)
    except Exception as exc:
        click.echo(f"Error installing collection: {exc}", err=True)
        sys.exit(1)

    if dry_run:
        click.echo(f"DRY RUN: Would install collection '{name}'")
        return

    if not installed:
        click.echo(f"No recipes found in collection '{name}'.")
        return

    click.echo(f"Installed {len(installed)} recipe(s) from {name}:")
    for f in installed:
        click.echo(f"  ✓ {f}")


@recipes.command("update")
@click.option("--collection", "collection", default=None, help="Collection to update")
@click.option("--all", "update_all", is_flag=True, help="Update all collections")
@click.option("--registry", "registry", default=None, help="Registry to check")
@click.option("--dry-run", is_flag=True, help="Show available updates without applying")
def recipes_update(collection, update_all, registry, dry_run):
    """Check for and apply updates to installed OCI recipe collections."""
    from spark_pulse.tools.oci_registry import check_updates, apply_updates

    try:
        updates = check_updates(collection=collection, registry=registry)
    except Exception as exc:
        click.echo(f"Error checking updates: {exc}", err=True)
        sys.exit(1)

    if not updates:
        click.echo("No updates available.")
        return

    click.echo("Available updates:")
    for u in updates:
        status_icon = "⚠" if u.local_changes else "✓"
        click.echo(
            f"  {status_icon} {u.collection}: {u.current_version} → {u.latest_version}"
        )
        if u.added_recipes:
            click.echo(f"     Added: {', '.join(u.added_recipes)}")
        if u.modified_recipes:
            click.echo(f"     Modified: {', '.join(u.modified_recipes)}")

    if dry_run:
        return

    # Apply updates
    update_params = []
    for u in updates:
        if u.local_changes:
            click.echo(f"  Skipping {u.collection}: local changes detected")
            continue
        update_params.append(
            {
                "collection": u.collection,
                "target_version": u.latest_version,
                "registry": registry,
            }
        )

    if not update_params:
        click.echo("No updates to apply.")
        return

    try:
        results = apply_updates(update_params)
        for r in results:
            if r["success"]:
                click.echo(
                    f"  ✓ Updated {r['collection']}: {len(r.get('installed', []))} recipes"
                )
            else:
                click.echo(
                    f"  ✗ Failed to update {r['collection']}: {r.get('error', 'unknown')}",
                    err=True,
                )
    except Exception as exc:
        click.echo(f"Error applying updates: {exc}", err=True)
        sys.exit(1)


@recipes.command("auto-update")
@click.option("--enable", is_flag=True, help="Turn auto-update on and save it")
@click.option("--disable", is_flag=True, help="Turn auto-update off and save it")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what would be updated and change nothing",
)
def recipes_auto_update(enable, disable, dry_run):
    """Switch recipe auto-update on or off, or run it once.

    With auto-update on, the control plane applies the updates it finds on
    every background check. With no option this runs one update now, if
    auto-update is on.
    """
    from spark_pulse.config import config
    from spark_pulse import config_store
    from spark_pulse.tools.oci_registry import run_auto_update

    if enable and disable:
        click.echo("Choose --enable or --disable, not both.", err=True)
        sys.exit(2)
    if (enable or disable) and dry_run:
        click.echo(
            "--dry-run changes nothing, so it cannot go with --enable or --disable.",
            err=True,
        )
        sys.exit(2)
    variable = config.oci_auto_update_env("oci_auto_update_enabled")
    if (enable or disable) and variable:
        click.echo(
            f"Error: {variable} is set in the environment, which decides this; "
            "nothing was saved.",
            err=True,
        )
        sys.exit(1)
    if enable:
        config.update(oci_auto_update_enabled=True)
        click.echo("Auto-update enabled.")
    elif disable:
        config.update(oci_auto_update_enabled=False)
        click.echo("Auto-update disabled.")
    if enable or disable:
        if config_store.store() is config_store.FILES:
            # A server reads its settings file once, at start.
            click.echo("A control plane that is already running needs a restart.")
    else:
        result = run_auto_update(dry_run=dry_run)
        if result.get("skipped"):
            click.echo(f"Auto-update skipped: {result.get('reason')}")
            return
        log_lines = result.get("log", [])
        for line in log_lines:
            click.echo(line)
        if result.get("dry_run"):
            click.echo(
                f"\nDry run: {result.get('would_update', 0)} collection(s) would be updated; nothing changed."
            )
            return
        updated = result.get("updated", 0)
        if updated:
            click.echo(f"\n{updated} recipe(s) updated.")
        else:
            click.echo("\nNo recipes updated.")


@main.group()
def oci():
    """OCI registry management commands."""
    pass


@oci.command("add-registry")
@click.argument("name")
@click.argument("url")
@click.option("--default", "set_default", is_flag=True, help="Set as default registry")
def oci_add_registry(name, url, set_default):
    """Add a new OCI registry."""
    from spark_pulse.tools.oci_registry import add_registry

    try:
        reg = add_registry(
            {
                "name": name,
                "url": url,
                "enabled": True,
                "default": set_default,
                "auth": {},
            }
        )
        click.echo(f"Added registry '{reg['name']}' ({reg['url']}).")
    except Exception as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@oci.command("list-registries")
def oci_list_registries():
    """List configured OCI registries."""
    from spark_pulse.tools.oci_registry import list_registries

    regs = list_registries()
    if not regs:
        click.echo("No registries configured.")
        return

    click.echo(
        f"{'Name':<20} {'URL':<50} {'Enabled':<8} {'Default':<8} {'Connected':<8}"
    )
    click.echo("─" * 94)
    for r in regs:
        enabled = "yes" if r.get("enabled") else "no"
        default = "yes" if r.get("default") else "no"
        connected = "yes" if r.get("connected") else "no"
        click.echo(
            f"{r['name']:<20} {r.get('url', ''):<50} {enabled:<8} {default:<8} {connected:<8}"
        )


@oci.command("remove-registry")
@click.argument("name")
def oci_remove_registry(name):
    """Remove an OCI registry."""
    from spark_pulse.tools.oci_registry import remove_registry

    if remove_registry(name):
        click.echo(f"Removed registry '{name}'.")
    else:
        click.echo(f"Registry '{name}' not found.", err=True)
        sys.exit(1)


@main.group()
def cluster():
    """Run several control planes over one database (the cluster key, the CA)."""


@cluster.group("key")
def cluster_key_group():
    """The cluster key every replica shares."""


@cluster_key_group.command("generate")
@click.option(
    "--file",
    "path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Where to write it (default: $SPARK_PULSE_CLUSTER_KEY_FILE, else "
    "~/.config/spark-pulse/cluster.key).",
)
@click.option("--force", is_flag=True, help="Overwrite an existing key.")
def cluster_key_generate(path, force):
    """Write a new 32-byte cluster key, readable by its owner only."""
    from spark_pulse import cluster as cluster_mod

    target = (
        path
        or cluster_mod.key_file()
        or Path.home() / ".config" / "spark-pulse" / "cluster.key"
    )
    try:
        written = cluster_mod.generate_key_file(target, force=force)
    except FileExistsError as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    click.echo(f"Wrote the cluster key to {written}.")
    click.echo(
        f"Give the same file to every control plane and set "
        f"{cluster_mod.CLUSTER_KEY_FILE_ENV} to its path. Back it up: without "
        "it the sealed CA cannot be opened and every node must re-enrol."
    )


def _rotation_committed(new_path: Path) -> bool | None:
    """Whether the rotation marker names the key in ``new_path``; None if unknown."""
    from spark_pulse import cluster as cluster_mod
    from spark_pulse import db

    try:
        new_id = cluster_mod.key_id(cluster_mod._read_key(new_path))
        with db.session_scope() as session:
            raw = session.get(db.Meta, cluster_mod.ROTATION_KEY)
            if raw is None:
                return False
            import json

            return json.loads(raw.value).get("key_id") == new_id
    except Exception:  # noqa: BLE001 - unknown is the answer
        return None


@cluster_key_group.command("rotate")
@click.option(
    "--new",
    "new_path",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="The new key file. Created (0600) when it does not exist.",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Rotate with every replica stopped (no leader to run on).",
)
@click.option(
    "--accept-unreadable",
    is_flag=True,
    help="Rotate even when some rows open under neither key (they stay as they are).",
)
def cluster_key_rotate(new_path, offline, accept_unreadable):
    """Re-seal everything under a new cluster key; run on the leader's machine.

    The CA and every node certificate stay exactly as they are, so no node
    re-enrols. Replicas still reading with the old key answer with an error
    naming the new key until each is pointed at it and restarted.
    """
    from spark_pulse import cluster as cluster_mod
    from spark_pulse import key_rotation, service

    from sqlalchemy.exc import SQLAlchemyError

    new_path = new_path.expanduser().absolute()
    created = False
    try:
        old_key = cluster_mod.cluster_key()
        current = cluster_mod.key_file()
        if current is not None and new_path == current.absolute():
            raise key_rotation.RotationError(
                "--new is the file in use; name a different path."
            )
        if cluster_mod.ha_configured():
            key_rotation.require_leader_host(offline=offline)
        created = not new_path.exists()
        if created:
            cluster_mod.generate_key_file(new_path)
        new_key = cluster_mod._read_key(new_path)
        report = key_rotation.rotate(
            old_key,
            new_key,
            new_key_file=str(new_path),
            accept_unreadable=accept_unreadable,
        )
    except (
        cluster_mod.ClusterKeyError,
        key_rotation.RotationError,
        SQLAlchemyError,
    ) as exc:
        committed = None
        if isinstance(exc, SQLAlchemyError):
            # The error may have come from the commit itself (the connection
            # dropped before the acknowledgement): ask the database whether the
            # rotation landed before deleting the only key that opens it.
            committed = _rotation_committed(new_path)
        if committed is True:
            click.echo(
                f"The database reported an error ({exc}), but the rotation was "
                f"committed: every sealed value is now under {new_path}. Keep "
                f"that file, set {cluster_mod.CLUSTER_KEY_FILE_ENV} to it on every "
                "replica and restart each one.",
                err=True,
            )
            sys.exit(1)
        if committed is None and isinstance(exc, SQLAlchemyError):
            click.echo(
                f"Refusing: {exc}. Could not tell whether the rotation was "
                f"committed, so {new_path} was kept: run `spark-pulse cluster key "
                "rotate` again once the database answers, or check the "
                f"{cluster_mod.ROTATION_KEY} row in meta before deleting it.",
                err=True,
            )
            sys.exit(1)
        if created:
            new_path.unlink(missing_ok=True)  # nothing was sealed under it
        click.echo(f"Refusing: {exc}", err=True)
        sys.exit(1)
    # Committed. What the operator must do comes first, before anything that
    # can fail: from here the old key no longer opens the database.
    click.echo(
        f"Rotated. Now give {new_path} to every replica, set "
        f"{cluster_mod.CLUSTER_KEY_FILE_ENV} to it and restart each one, this "
        "one too. Until a replica restarts it reads with the old key, and what "
        "it seals is refused with an error naming the new one. Back the new key "
        "up; keep the old one until every replica is on the new."
    )
    if created:
        click.echo(f"Wrote the new cluster key to {new_path}.")
    for column, count in report.resealed.items():
        click.echo(f"  {column}: {count} re-sealed")
    if report.unreadable:
        click.echo(
            f"COULD NOT OPEN {len(report.unreadable)} rows under either key "
            "(left as they were, still unreadable):",
            err=True,
        )
        for table, count in report.unreadable_counts.items():
            click.echo(f"  {table}: {count}", err=True)
        for label in report.unreadable[:10]:
            click.echo(f"    {label}", err=True)
        if len(report.unreadable) > 10:
            click.echo(f"    and {len(report.unreadable) - 10} more", err=True)
        click.echo(
            "These rows stay unreadable until restored from a backup or re-entered.",
            err=True,
        )
    click.echo(
        f"Re-sealed {report.total} values under key {report.new_key_id} and "
        "verified each. The CA and the node certificates were not touched."
    )
    for table, count in report.already_rotated.items():
        click.echo(f"  {table}: {count} already under the new key")
    try:
        if current is not None:
            changed, failed, unmatched = service.point_cluster_key(
                str(current.absolute()), str(new_path)
            )
            for path in unmatched:
                click.echo(
                    f"{cluster_mod.CLUSTER_KEY_FILE_ENV} is set in {path} but "
                    "not to the old key file as an absolute path (systemd expands neither "
                    "~ nor a relative path), so it was not changed; set it to "
                    f"{new_path} by hand.",
                    err=True,
                )
            for path in changed:
                click.echo(
                    f"Pointed {cluster_mod.CLUSTER_KEY_FILE_ENV} in {path} at the "
                    "new key."
                )
            for path in failed:
                click.echo(f"Could not write {path}; edit it by hand.", err=True)
    except Exception as exc:  # noqa: BLE001 - the rotation itself is done
        click.echo(
            f"Could not update the service environment file ({exc}); set "
            f"{cluster_mod.CLUSTER_KEY_FILE_ENV}={new_path} by hand.",
            err=True,
        )
    if report.unreadable:
        sys.exit(3)


@cluster.command("adopt-ca")
@click.option(
    "--directory",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="The agent directory holding ca/ (default: the control plane's own).",
)
def cluster_adopt_ca(directory):
    """Import this machine's file CA into the shared database, once."""
    from spark_pulse import cluster as cluster_mod
    from spark_pulse.agent import ca_store
    from spark_pulse.app import agent_state_dir

    # The control plane's own directory, which is where its CA lives.
    base = directory or agent_state_dir()
    try:
        cluster_mod.cluster_key()
        warning = cluster_mod.key_permission_warning()
        if warning:
            click.echo(f"Warning: {warning}.", err=True)
        if not cluster_mod.ha_mode():
            from sqlalchemy.engine import make_url

            from spark_pulse import db

            target = make_url(db.database_url()).render_as_string(hide_password=True)
            click.echo(
                f"Refusing to adopt: this would write the CA into {target}, which "
                "is not a PostgreSQL database. Point SPARK_PULSE_DATABASE_URL at "
                "the shared PostgreSQL first.",
                err=True,
            )
            sys.exit(1)
        from spark_pulse.agent import ssh_store
        from spark_pulse.tools.ssh import known_hosts_path

        # Check the SSH key first, so a broken one fails before the CA moves.
        ssh_store.check_adoptable(base, known_hosts_path())
        adopted = ca_store.adopt_file_ca(base / "ca")

        # The key every node trusts and the host keys confirmed at bootstrap
        # travel with the CA (#310).
        ssh_adopted = ssh_store.adopt_files(base, known_hosts_path())
    except (cluster_mod.ClusterKeyError, ca_store.AdoptRefused) as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    if adopted:
        click.echo("Adopted the CA into the database; its nodes stay enrolled.")
    else:
        click.echo("The CA was already adopted; nothing changed.")
    if ssh_adopted:
        click.echo("Adopted the SSH bootstrap key and known hosts as well.")


@cluster.command("adopt-settings")
@click.option(
    "--settings",
    "settings_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="A replica's settings.json (default: this machine's).",
)
@click.option(
    "--secrets",
    "secrets_file",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="A replica's secrets.json (default: this machine's).",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Replace the settings already in the database and merge these secrets "
        "over the sealed ones. Needs --settings and --secrets."
    ),
)
def cluster_adopt_settings(settings_file, secrets_file, force):
    """Import settings.json and secrets.json into the shared database.

    The first HA start does this on its own from this machine's files; run this
    to take another replica's files instead (or again, with --force). The files
    are read strictly and left as they are.
    """
    from spark_pulse import cluster as cluster_mod
    from spark_pulse import config as config_mod
    from spark_pulse import config_store

    try:
        cluster_mod.cluster_key()
        if not cluster_mod.ha_mode():
            click.echo(
                "Refusing to adopt: the database is not PostgreSQL. Point "
                "SPARK_PULSE_DATABASE_URL at the shared PostgreSQL first.",
                err=True,
            )
            sys.exit(1)
        if force and not (settings_file and secrets_file):
            click.echo(
                "--force needs both --settings and --secrets: it replaces what "
                "is in the database, so say which files it comes from.",
                err=True,
            )
            sys.exit(1)
        explicit = settings_file or secrets_file
        imported = config_store.DbConfigStore().import_files(
            settings_file or (config_mod._SETTINGS_PATH if explicit else None),
            secrets_file or (config_mod._SECRETS_PATH if explicit else None),
            force=force,
        )
    except (cluster_mod.ClusterKeyError, config_store.ConfigImportError) as exc:
        click.echo(str(exc), err=True)
        sys.exit(1)
    if imported:
        click.echo("Imported the settings and secrets into the database.")
    else:
        click.echo("They were already imported; nothing changed (use --force).")


@main.group("db")
def db_group():
    """The control plane's database."""


@db_group.command("copy")
@click.option(
    "--to",
    "target",
    default=None,
    help="The empty target database URL, e.g. postgresql+psycopg://user:pw@host/db. "
    "Or set SPARK_PULSE_COPY_TO, or pass - to read it from stdin: the password "
    "then stays off the command line.",
)
def db_copy(target):
    """Copy every table of the current database into an empty one.

    Moves a single control plane to PostgreSQL keeping its node ledger, run
    history, benchmarks, customisations and OAuth grants, so nodes stay
    enrolled. Stop the control plane first. Sealed values are copied as they
    are: the cluster key stays the same.
    """
    from spark_pulse import db as db_mod
    from spark_pulse import db_copy as copier

    if target == "-":
        target = sys.stdin.readline().strip()
    target = target or os.environ.get("SPARK_PULSE_COPY_TO", "").strip()
    if not target:
        click.echo(
            "Refusing: name the target with --to, SPARK_PULSE_COPY_TO or - (stdin).",
            err=True,
        )
        sys.exit(1)
    source = db_mod.database_url()
    try:
        report = copier.copy_database(source, target)
    except copier.CopyError as exc:
        click.echo(f"Refusing: {exc}", err=True)
        sys.exit(1)
    click.echo(
        f"Copied {report.source} to {report.target} (schema {report.schema_version})."
    )
    for name, count in report.copied.items():
        click.echo(
            f"  {name}: {count} rows (target holds {report.verified[name]}, "
            f"content {report.digests[name][:12]})"
        )
    click.echo(
        f"{report.total} rows in all; counts and contents verified. Now set "
        "SPARK_PULSE_DATABASE_URL to the target."
    )


if __name__ == "__main__":
    main()
