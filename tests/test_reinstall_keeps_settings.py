"""``spark-pulse install`` run again keeps what the installed service has.

Moving from pip to uv asks people to reinstall. That must not turn an open LAN
install (0.0.0.0, with the operator's own env lines) into a loopback-only one.
"""

from __future__ import annotations

import stat
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from spark_pulse import cli, service
from spark_pulse.cli import main


@pytest.fixture
def home(monkeypatch, tmp_path):
    package_dir = tmp_path / "package" / "spark_pulse"
    (package_dir / "data").mkdir(parents=True)
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(service, "_get_package_dir", lambda: package_dir)
    monkeypatch.setattr(service.sys, "executable", "/tmp/venv/bin/python")
    monkeypatch.setattr(service, "_run_cmd", lambda *a, **k: SimpleNamespace(stdout=""))
    monkeypatch.setattr(service, "_agent_privilege_notes", lambda *a: [])
    monkeypatch.setattr(cli, "default_service_user", lambda: "alice")
    monkeypatch.setattr(service, "default_service_user", lambda: "alice")
    monkeypatch.setattr(service, "_settings_path", lambda user: tmp_path / "s.json")
    return tmp_path


def _unit(home):
    return (home / ".config/systemd/user" / service.SERVICE_NAME).read_text()


def _env_path(home):
    return home / ".config/spark-pulse/spark-pulse.env"


_ALLOW = "SPARK_PULSE_ALLOW_INSECURE_BIND=1\n"


def _install(*args):
    return CliRunner().invoke(main, ["install", "--user", "--no-start", *args])


def test_a_first_install_is_loopback_on_the_default_port(home):
    result = _install()
    assert result.exit_code == 0, result.output
    assert "--host 127.0.0.1 --port 8100" in _unit(home)
    assert "Kept from the installed service" not in result.output


def test_a_reinstall_keeps_host_port_and_the_operators_own_lines(home):
    assert _install("--host", "0.0.0.0", "--port", "9000").exit_code == 0
    env = _env_path(home)
    env.write_text(
        "# set by hand\n"
        "SPARK_PULSE_ALLOW_INSECURE_BIND=1\n"
        "WEBUI_PORT=9000\n"
        "\n"
        "HF_TOKEN=hf_supersecret\n"
        "SPARK_PULSE_ALLOWED_HOSTS=spark.corp.example\n"
    )
    result = _install()
    assert result.exit_code == 0, result.output
    assert "--host 0.0.0.0 --port 9000" in _unit(home)
    assert "SPARK_PULSE_BIND_HOST=0.0.0.0" in _unit(home)
    assert env.read_text() == (
        "# set by hand\n"
        "SPARK_PULSE_ALLOW_INSECURE_BIND=1\n"
        "WEBUI_PORT=9000\n"
        "\n"
        "HF_TOKEN=hf_supersecret\n"
        "SPARK_PULSE_ALLOWED_HOSTS=spark.corp.example\n"
    )
    assert (
        "Kept from the installed service: host 0.0.0.0, port 9000, 3 other lines"
        in (result.output)
    )
    assert "SPARK_PULSE_ALLOWED_HOSTS" in result.output
    assert "hf_supersecret" not in result.output


def test_given_flags_win_and_update_the_port_line_in_place(home):
    assert _install("--host", "0.0.0.0", "--port", "9000").exit_code == 0
    env = _env_path(home)
    env.write_text("A=1\nWEBUI_PORT=9000\nB=2\n" + _ALLOW)
    result = _install("--port", "9100")
    assert result.exit_code == 0, result.output
    assert "--host 0.0.0.0 --port 9100" in _unit(home)  # host kept, port given
    assert env.read_text() == "A=1\nWEBUI_PORT=9100\nB=2\n" + _ALLOW
    result = _install("--host", "127.0.0.1", "--port", "8200")
    assert "--host 127.0.0.1 --port 8200" in _unit(home)


def test_a_first_install_on_all_interfaces_with_sign_in_off_only_warns(home):
    result = _install("--host", "0.0.0.0")
    assert result.exit_code == 0
    assert "binding 0.0.0.0 with auth disabled" in result.output


def test_a_unit_edited_by_hand_stops_the_install_unless_both_flags_are_given(home):
    assert _install("--host", "0.0.0.0", "--port", "9000").exit_code == 0
    unit = home / ".config/systemd/user" / service.SERVICE_NAME
    unit.write_text(
        unit.read_text()
        + "ExecStartPre=/usr/bin/true\nEnvironment=SOME_API_TOKEN=hunter2\n"
    )
    env = _env_path(home)
    before = (unit.read_bytes(), env.read_bytes())
    for flags in ([], ["--host", "127.0.0.1"], ["--port", "8100"]):
        result = _install(*flags)
        assert result.exit_code == 2, result.output
        assert "edited by hand" in result.output
        assert "both --host and --port" in result.output
        assert "hunter2" not in result.output
        assert (unit.read_bytes(), env.read_bytes()) == before
    # The variable's name is shown, never its value.
    unit.write_text(unit.read_text().replace("ExecStartPre=/usr/bin/true\n", ""))
    result = _install()
    assert "Environment=SOME_API_TOKEN=<value not shown>" in result.output
    result = _install("--host", "127.0.0.1", "--port", "8100")
    assert result.exit_code == 0, result.output
    assert "--host 127.0.0.1 --port 8100" in _unit(home)


def test_a_unit_that_cannot_be_parsed_is_not_guessed_at(home):
    unit_dir = home / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    (unit_dir / service.SERVICE_NAME).write_text("not a unit at all\n")
    bind, problem = service.installed_bind("user")
    assert bind is None and "edited by hand" in problem
    (unit_dir / service.SERVICE_NAME).write_text(
        "[Unit]\nDescription=Spark Pulse Web UI\n"
    )
    bind, problem = service.installed_bind("user")
    assert bind is None and "no ExecStart" in problem


def test_two_different_bind_hosts_in_one_unit_are_refused(home):
    assert _install("--host", "0.0.0.0").exit_code == 0
    _env_path(home).write_text(_env_path(home).read_text() + _ALLOW)
    unit = home / ".config/systemd/user" / service.SERVICE_NAME
    unit.write_text(
        unit.read_text().replace(
            "SPARK_PULSE_BIND_HOST=0.0.0.0", "SPARK_PULSE_BIND_HOST=127.0.0.1"
        )
    )
    bind, problem = service.installed_bind("user")
    assert bind is None and "two different bind hosts" in problem


def test_the_file_mode_is_kept_and_never_loosened(home):
    assert _install().exit_code == 0
    env = _env_path(home)
    env.write_text("TOKEN_FOR_X=abc\nWEBUI_PORT=8100\n")
    env.chmod(0o600)
    _install()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_a_control_role_reinstall_keeps_its_settings_and_the_operators_lines(home):
    args = [
        "--role",
        "control",
        "--database-url",
        "postgresql://u:p@db/x",
        "--cluster-key-file",
        "/etc/k",
        "--advertise-url",
        "https://c.example",
        "--host",
        "0.0.0.0",
    ]
    assert _install(*args).exit_code == 0
    env = _env_path(home)
    env.write_text(
        env.read_text() + "# mine\nSPARK_PULSE_ALLOWED_HOSTS=a.example\n" + _ALLOW
    )
    result = _install()
    assert result.exit_code == 0, result.output
    text = env.read_text()
    assert "SPARK_PULSE_ROLE=control" in text
    assert "SPARK_PULSE_DATABASE_URL=postgresql://u:p@db/x" in text
    assert "# mine\nSPARK_PULSE_ALLOWED_HOSTS=a.example\n" in text
    assert "--host 0.0.0.0" in _unit(home)
    assert "postgresql://" not in result.output
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_switching_back_to_both_drops_only_the_installers_own_role_lines(home):
    assert _install("--role", "control").exit_code == 0
    env = _env_path(home)
    env.write_text(env.read_text() + "KEEP_ME=1\n")
    assert _install("--role", "both").exit_code == 0
    text = env.read_text()
    assert "SPARK_PULSE_ROLE" not in text
    assert "SPARK_PULSE_CONTROL_AGENT" not in text
    assert "KEEP_ME=1" in text


def test_a_control_only_reinstall_keeps_it_and_the_other_lines(home):
    assert _install("--control-only", "--host", "0.0.0.0").exit_code == 0
    env = _env_path(home)
    env.write_text(env.read_text() + "KEEP_ME=1\n" + _ALLOW)
    assert _install().exit_code == 0
    assert "SPARK_PULSE_CONTROL_AGENT=off" in env.read_text()
    assert "KEEP_ME=1" in env.read_text()
    assert "--host 0.0.0.0" in _unit(home)
    assert "docker.service" not in _unit(home)


def test_system_scope_reads_the_system_unit_and_env(monkeypatch, tmp_path):
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    monkeypatch.setattr(service, "_get_unit_dir", lambda scope="system": unit_dir)
    monkeypatch.setattr(
        service, "_get_env_file", lambda scope="system": tmp_path / "x.env"
    )
    monkeypatch.setattr(service, "_get_service_dir", lambda scope="system": tmp_path)
    monkeypatch.setattr(service, "_get_package_dir", lambda: tmp_path)
    monkeypatch.setattr(service, "_run_cmd", lambda *a, **k: SimpleNamespace(stdout=""))
    monkeypatch.setattr(service, "_agent_privilege_notes", lambda *a: [])
    service.install_systemd(host="0.0.0.0", port=9001, user="svc", start=False)
    (tmp_path / "x.env").write_text("WEBUI_PORT=9001\nKEEP=1\n")
    assert service.installed_bind("system") == (("0.0.0.0", 9001), None)
    assert service.kept_env_names("system") == ["KEEP"]


def test_merge_env_updates_in_place_drops_repeats_and_removes_unset_keys():
    text, kept = service.merge_env(
        "# c\nWEBUI_PORT=1\nX=1\nWEBUI_PORT=2\nSPARK_PULSE_ROLE=control\n",
        {"WEBUI_PORT": "WEBUI_PORT=8100\n", "SPARK_PULSE_ROLE": None},
    )
    assert text == "# c\nWEBUI_PORT=8100\nX=1\n"
    assert kept == ["X"]
    text, _ = service.merge_env("X=1", {"WEBUI_PORT": "WEBUI_PORT=8100\n"})
    assert text == "X=1\nWEBUI_PORT=8100\n"


# ── A reinstall never takes a working service down ──────────────────────────

_OLD_UNIT_ENV = "SPARK_VLLM_PATH=/opt/vllm\nWEBUI_PORT=8100\n"


def _old_release_install(home):
    """A user unit from an older release: 0.0.0.0, no BIND_HOST line."""
    unit_dir = home / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    text = service._USER_SERVICE_TEMPLATE.format(
        docker_after=" docker.service",
        work_dir=home / "w",
        env_file=_env_path(home),
        host="0.0.0.0",
        port=8100,
        python_exe="/tmp/venv/bin/python",
        control_env="",
    ).replace("Environment=SPARK_PULSE_BIND_HOST=0.0.0.0\n", "")
    assert "BIND_HOST" not in text
    (unit_dir / service.SERVICE_NAME).write_text(text)
    _env_path(home).parent.mkdir(parents=True)
    _env_path(home).write_text(_OLD_UNIT_ENV)


def test_an_old_open_install_is_refused_with_nothing_changed_then_accepted(home):
    _old_release_install(home)
    unit = home / ".config/systemd/user" / service.SERVICE_NAME
    env = _env_path(home)
    before = (unit.read_bytes(), env.read_bytes())

    result = _install()

    assert result.exit_code == 1
    assert "would not start on 0.0.0.0:8100" in result.output
    assert "SPARK_PULSE_ALLOW_INSECURE_BIND=1" in result.output
    assert str(env) in result.output
    assert "sign-in" in result.output
    assert (unit.read_bytes(), env.read_bytes()) == before  # and none added for them

    env.write_text(_OLD_UNIT_ENV + _ALLOW)
    result = _install()
    assert result.exit_code == 0, result.output
    assert "--host 0.0.0.0 --port 8100" in _unit(home)
    assert env.read_text() == "SPARK_VLLM_PATH=/opt/vllm\nWEBUI_PORT=8100\n" + _ALLOW


def test_sign_in_on_in_the_env_file_lets_the_reinstall_through(home):
    _old_release_install(home)
    env = _env_path(home)
    env.write_text(_OLD_UNIT_ENV + "SPARK_PULSE_AUTH_ENABLED=true\n")
    assert _install().exit_code == 0
    assert "--host 0.0.0.0" in _unit(home)


def test_the_check_reads_the_merged_env_file_not_this_shell(home, monkeypatch):
    _old_release_install(home)
    monkeypatch.setenv("SPARK_PULSE_ALLOW_INSECURE_BIND", "1")
    monkeypatch.setenv("SPARK_PULSE_AUTH_ENABLED", "true")
    assert _install().exit_code == 1


def test_sign_in_in_the_service_users_settings_counts(home, monkeypatch):
    _old_release_install(home)
    (home / "s.json").write_text('{"auth_enabled": true}')
    assert _install().exit_code == 0


def test_an_explicit_open_host_on_a_reinstall_is_refused_too(home):
    assert _install().exit_code == 0
    result = _install("--host", "0.0.0.0")
    assert result.exit_code == 1
    assert "--host 127.0.0.1" in _unit(home)


def test_an_unreadable_env_file_stops_the_install_instead_of_being_overwritten(
    home, monkeypatch
):
    assert _install().exit_code == 0
    env = _env_path(home)
    env.write_text("PRECIOUS=1\n")
    real = service.Path.read_text

    def refuse(self, *args, **kwargs):
        if self == env:
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(service.Path, "read_text", refuse)
    unit_before = (home / ".config/systemd/user" / service.SERVICE_NAME).read_bytes()
    result = _install()
    assert result.exit_code == 1
    assert "cannot be read" in result.output
    monkeypatch.undo()
    assert env.read_text() == "PRECIOUS=1\n"
    assert (
        home / ".config/systemd/user" / service.SERVICE_NAME
    ).read_bytes() == unit_before


def test_only_a_missing_env_file_counts_as_empty(home):
    assert service.read_env_text("user") == ("", None)
    with pytest.raises(service.EnvFileUnreadable):
        env = _env_path(home)
        env.parent.mkdir(parents=True)
        env.write_bytes(b"\xff\xfe not utf-8")
        service.read_env_text("user")
