from types import SimpleNamespace

from spark_pulse import service


def test_get_service_dir_by_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)

    assert service._get_service_dir("system") == service.Path("/var/lib/spark-pulse")
    assert (
        service._get_service_dir("user")
        == tmp_path / ".local" / "share" / "spark-pulse"
    )


def test_systemctl_cmd_includes_user_flag_for_user_scope():
    assert service._systemctl_cmd(["status", service.SERVICE_NAME], scope="system") == [
        "systemctl",
        "status",
        service.SERVICE_NAME,
    ]
    assert service._systemctl_cmd(["status", service.SERVICE_NAME], scope="user") == [
        "systemctl",
        "--user",
        "status",
        service.SERVICE_NAME,
    ]


def test_render_service_content_user_scope_omits_user_directive(monkeypatch, tmp_path):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(service.sys, "executable", "/tmp/venv/bin/python")

    content = service._render_service_content(
        scope="user",
        user="alice",
        work_dir=tmp_path / ".local" / "share" / "spark-pulse",
        env_file=tmp_path / ".config" / "spark-pulse" / "spark-pulse.env",
        host="127.0.0.1",
        port=8100,
        data_dir=tmp_path / "data",
    )

    assert "WantedBy=default.target" in content
    assert "\nUser=" not in content
    assert "ExecStart=/tmp/venv/bin/python -m uvicorn spark_pulse.app:app" in content


def test_install_systemd_user_scope_writes_user_files(monkeypatch, tmp_path):
    package_dir = tmp_path / "package" / "spark_pulse"
    data_dir = package_dir / "data"
    data_dir.mkdir(parents=True)

    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(service, "_get_package_dir", lambda: package_dir)
    monkeypatch.setattr(service.sys, "executable", "/usr/bin/python3")

    calls = []

    def fake_run(cmd, check=True):
        calls.append((cmd, check))
        return SimpleNamespace(stdout="active")

    monkeypatch.setattr(service, "_run_cmd", fake_run)

    service.install_systemd(scope="user", start=False)

    unit_file = tmp_path / ".config" / "systemd" / "user" / service.SERVICE_NAME
    env_file = tmp_path / ".config" / "spark-pulse" / "spark-pulse.env"

    assert unit_file.exists()
    assert env_file.exists()
    assert "WEBUI_PORT=8100" in env_file.read_text()
    assert calls == [
        (["systemctl", "--user", "daemon-reload"], True),
        (["systemctl", "--user", "enable", service.SERVICE_NAME], True),
    ]


def test_get_status_user_scope_uses_systemctl_user(monkeypatch):
    seen = []

    def fake_run(cmd, check=True):
        seen.append((cmd, check))
        return SimpleNamespace(stdout="active\n")

    monkeypatch.setattr(service, "_run_cmd", fake_run)

    assert service.get_status(scope="user") == "active"
    assert seen == [(["systemctl", "--user", "is-active", service.SERVICE_NAME], False)]


def test_a_control_only_unit_sets_the_env_and_needs_no_docker(monkeypatch, tmp_path):
    monkeypatch.setattr(service.sys, "executable", "/tmp/venv/bin/python")
    kwargs = dict(
        user="alice",
        work_dir=tmp_path,
        env_file=tmp_path / "e.env",
        host="127.0.0.1",
        port=8100,
        data_dir=tmp_path / "data",
    )
    for scope in ("system", "user"):
        plain = service._render_service_content(scope=scope, **kwargs)
        only = service._render_service_content(scope=scope, control_only=True, **kwargs)
        assert "SPARK_PULSE_CONTROL_AGENT" not in plain
        assert "docker.service" in plain
        assert "Environment=SPARK_PULSE_CONTROL_AGENT=off\n" in only
        assert "docker.service" not in only


def _install_into(monkeypatch, tmp_path, **kwargs):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(service.sys, "executable", "/tmp/venv/bin/python")
    monkeypatch.setattr(service, "_run_cmd", lambda *a, **k: SimpleNamespace(stdout=""))
    monkeypatch.setattr(service, "_agent_privilege_notes", lambda *a: [])
    service.install_systemd(scope="user", user="alice", start=False, **kwargs)
    unit = (tmp_path / ".config/systemd/user" / service.SERVICE_NAME).read_text()
    env = (tmp_path / ".config/spark-pulse/spark-pulse.env").read_text()
    return unit, env


def test_the_both_role_is_the_unit_and_env_it_always_was(monkeypatch, tmp_path):
    unit, env = _install_into(monkeypatch, tmp_path)
    assert env == "WEBUI_PORT=8100\n"
    assert "Requires=docker.service" in unit or "docker.service" in unit
    assert service.read_role("user") == "both"


def test_the_control_role_has_no_docker_requirement_and_records_the_role(
    monkeypatch, tmp_path
):
    unit, env = _install_into(
        monkeypatch,
        tmp_path,
        control_only=True,
        env_extra={
            "SPARK_PULSE_ROLE": "control",
            "SPARK_PULSE_DATABASE_URL": "postgresql+psycopg://u:p@db/sp",
            "SPARK_PULSE_ADVERTISE_URL": "https://a.example",
        },
    )
    assert "docker.service" not in unit
    assert "Environment=SPARK_PULSE_CONTROL_AGENT=off" in unit
    assert "SPARK_PULSE_ROLE=control\n" in env
    assert "SPARK_PULSE_DATABASE_URL=postgresql+psycopg://u:p@db/sp\n" in env
    mode = (tmp_path / ".config/spark-pulse/spark-pulse.env").stat().st_mode
    assert mode & 0o77 == 0
    assert service.read_role("user") == "control"


def test_an_env_value_with_a_newline_is_refused():
    import pytest

    with pytest.raises(ValueError):
        service.render_env_line("SPARK_PULSE_DATABASE_URL", "x\nEvil=1")


def test_the_role_is_agent_when_only_the_agents_unit_exists(monkeypatch, tmp_path):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    assert service.read_role("user") == "both"
    unit = tmp_path / ".config/systemd/user" / service.AGENT_UNIT_NAME
    unit.parent.mkdir(parents=True)
    unit.write_text("")
    assert service.read_role("user") == "agent"


def test_the_both_unit_pins_its_docker_dependency_lines(monkeypatch, tmp_path):
    unit, _ = _install_into(monkeypatch, tmp_path)
    assert "After=network.target docker.service\n" in unit
    system = service._render_service_content(
        scope="system",
        user="a",
        work_dir=tmp_path,
        env_file=tmp_path / "e",
        host="127.0.0.1",
        port=8100,
        data_dir=tmp_path,
    )
    assert "After=network.target docker.service\nRequires=docker.service\n" in system


def test_env_values_are_quoted_for_systemd_and_read_back():
    for value in ('p"a ss', "back\\slash", "trail ", "it's", "a#b", "plain"):
        line = service.render_env_line("K", value)
        assert service.parse_env_value(line.split("=", 1)[1]) == value
    assert service.render_env_line("K", "plain") == "K=plain\n"
    assert service.render_env_line("K", 'a"b') == 'K="a\\"b"\n'


def test_the_env_file_is_private_from_the_start_and_never_widened(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    path = tmp_path / "e.env"
    service._write_env_file(path, "A=1\n", private=True, system=True)
    assert path.stat().st_mode & 0o777 == 0o600
    service._write_env_file(path, "A=2\n", private=True, system=True)
    assert path.stat().st_mode & 0o777 == 0o600


def test_read_role_checks_both_scopes_before_the_agent_unit(monkeypatch, tmp_path):
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    system_env = tmp_path / "system.env"
    system_env.write_text("SPARK_PULSE_ROLE=control\n")
    monkeypatch.setattr(
        service,
        "_get_env_file",
        lambda scope="system": system_env if scope == "system" else tmp_path / "no",
    )
    unit = tmp_path / ".config/systemd/user" / service.AGENT_UNIT_NAME
    unit.parent.mkdir(parents=True)
    unit.write_text("")
    assert service.read_role("user") == "control"


def test_read_role_answers_from_the_requested_scope_alone_when_its_file_exists(
    monkeypatch, tmp_path
):
    # A leftover system file says control; the user scope's own file has no role
    # line (both). `status --user` must not print the system file's role.
    system_env = tmp_path / "system.env"
    system_env.write_text("SPARK_PULSE_ROLE=control\n")
    user_env = tmp_path / "user.env"
    user_env.write_text("WEBUI_PORT=8100\n")
    monkeypatch.setattr(
        service,
        "_get_env_file",
        lambda scope="system": system_env if scope == "system" else user_env,
    )
    assert service.read_role("user") == "both"
    assert service.read_role("system") == "control"


def test_a_database_url_makes_a_reinstalled_env_file_0600_and_none_leaves_0644(
    monkeypatch, tmp_path
):
    path = tmp_path / "e.env"
    path.write_text("old\n")
    path.chmod(0o644)
    service._write_env_file(path, "A=1\n", private=True, system=True)
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    service._write_env_file(path, "A=1\n", private=False, system=True)
    assert path.stat().st_mode & 0o777 == 0o644
    service._write_env_file(path, "A=1\n", private=False, system=False)
    assert path.stat().st_mode & 0o777 == 0o600


def test_point_cluster_key_compares_paths_and_reports_other_values(
    monkeypatch, tmp_path
):
    old = tmp_path / "old.key"
    old.write_text("x")
    new = tmp_path / "new.key"
    same = tmp_path / "system.env"
    same.write_text(f"SPARK_PULSE_CLUSTER_KEY_FILE={tmp_path}/./old.key\n")
    other = tmp_path / "user.env"
    other.write_text("SPARK_PULSE_CLUSTER_KEY_FILE=/somewhere/else.key\n")
    monkeypatch.setattr(
        service,
        "_get_env_file",
        lambda scope="system": same if scope == "system" else other,
    )
    changed, failed, unmatched = service.point_cluster_key(str(old), str(new))
    assert changed == [same] and failed == [] and unmatched == [other]
    assert str(new) in same.read_text()
    assert other.read_text() == "SPARK_PULSE_CLUSTER_KEY_FILE=/somewhere/else.key\n"
