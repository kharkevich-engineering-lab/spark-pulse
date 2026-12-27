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
    env.write_text("A=1\nWEBUI_PORT=9000\nB=2\n")
    result = _install("--port", "9100")
    assert result.exit_code == 0, result.output
    assert "--host 0.0.0.0 --port 9100" in _unit(home)  # host kept, port given
    assert env.read_text() == "A=1\nWEBUI_PORT=9100\nB=2\n"
    result = _install("--host", "127.0.0.1", "--port", "8200")
    assert "--host 127.0.0.1 --port 8200" in _unit(home)


def test_a_kept_non_loopback_host_with_sign_in_off_gets_the_same_warning(home):
    assert _install("--host", "0.0.0.0").exit_code == 0
    result = _install()
    assert "binding 0.0.0.0 with auth disabled" in result.output


def test_a_unit_edited_by_hand_is_named_and_nothing_is_kept(home):
    assert _install("--host", "0.0.0.0", "--port", "9000").exit_code == 0
    unit = home / ".config/systemd/user" / service.SERVICE_NAME
    unit.write_text(unit.read_text() + "ExecStartPre=/usr/bin/true\n")
    result = _install()
    assert result.exit_code == 0, result.output
    assert "edited by hand" in result.output
    assert "ExecStartPre" in result.output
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
    env.write_text(env.read_text() + "# mine\nSPARK_PULSE_ALLOWED_HOSTS=a.example\n")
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
    env.write_text(env.read_text() + "KEEP_ME=1\n")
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
