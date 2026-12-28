"""``spark-pulse-agent install`` and ``render`` (#359).

The Rust renderers are held to fixtures generated from the Python ones; the
Python ones stay until the SSH install runs the agent's installer (#360), so
this file is also what stops the two from drifting meanwhile. The binary is the
host build the suite already makes (``cargo build --release`` in CI).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from spark_pulse.agent.bundle import MissingAgentBinary, host_binary

FIXTURES = Path(__file__).resolve().parent.parent / "agent" / "tests" / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


@pytest.fixture(scope="module")
def agent() -> Path:
    try:
        return host_binary()
    except MissingAgentBinary:
        if os.environ.get("SPARK_PULSE_REQUIRE_RUST"):
            pytest.fail("SPARK_PULSE_REQUIRE_RUST is set but no agent binary exists")
        pytest.skip("no agent binary on this machine")


_SUDOS: dict[str, str] = {}


def _sudo_path(version: str) -> str:
    """A ``PATH`` whose first ``sudo`` answers ``-V`` with ``version``: what the
    agent reads for the machine it runs on. No test here depends on the sudo of
    the machine it runs on (a CI runner may have sudo-rs)."""
    if version not in _SUDOS:
        directory = Path(tempfile.mkdtemp(prefix="sp-fake-sudo-"))
        sudo = directory / "sudo"
        sudo.write_text(f"#!/bin/sh\necho '{version}'\n")
        sudo.chmod(0o755)
        _SUDOS[version] = str(directory)
    return f"{_SUDOS[version]}{os.pathsep}{os.environ['PATH']}"


CURRENT_SUDO = "Sudo version 1.9.15p5"


def _run(agent: Path, *args: str, env: dict | None = None, sudo: str = CURRENT_SUDO):
    return subprocess.run(
        [str(agent), *args],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": _sudo_path(sudo), **(env or {})},
        timeout=60,
    )


@pytest.mark.parametrize("kind", ["nmcli", "memory", "tuning"])
def test_render_sudoers_prints_the_fixture(agent, kind):
    rendered = _run(agent, "render", "sudoers", kind, "--user", "spark")
    assert rendered.returncode == 0, rendered.stderr
    assert rendered.stdout == _fixture(f"sudoers-{kind}")


@pytest.mark.parametrize(
    ("this_machine", "target", "target_takes"),
    [
        ("sudo-rs 0.2.13", "Sudo version 1.9.15p5", True),
        ("Sudo version 1.9.15p5", "sudo-rs 0.2.13", False),
        ("Sudo version 1.9.15p5", "Sudo version 1.9.9", False),
        ("Sudo version 1.9.15p5", "", False),
    ],
)
def test_a_render_for_another_machine_follows_that_machines_sudo(
    agent, this_machine, target, target_takes
):
    rendered = _run(
        agent,
        "render",
        "sudoers",
        "nmcli",
        "--user",
        "spark",
        "--sudo-version",
        target,
        sudo=this_machine,
    )
    if target_takes:
        assert rendered.returncode == 0 and rendered.stdout == _fixture("sudoers-nmcli")
    else:
        # Its own status, so the caller can warn and write the others.
        assert rendered.returncode == 3 and rendered.stdout == ""
    # The others never need the regular expressions.
    other = _run(
        agent,
        "render",
        "sudoers",
        "memory",
        "--user",
        "spark",
        "--sudo-version",
        target,
        sudo=this_machine,
    )
    assert other.returncode == 0


@pytest.mark.parametrize(
    ("this_machine", "takes"),
    [("Sudo version 1.9.15p5", True), ("sudo-rs 0.2.13", False)],
)
def test_a_render_that_names_no_sudo_follows_this_machines(agent, this_machine, takes):
    rendered = _run(
        agent, "render", "sudoers", "nmcli", "--user", "spark", sudo=this_machine
    )
    assert (rendered.returncode == 0) is takes


@pytest.mark.parametrize(
    "name,fixture", [("", "unit-user.service"), ("spark-02", "unit-user-named.service")]
)
def test_render_unit_prints_the_fixture(agent, name, fixture):
    rendered = _run(
        agent,
        "render",
        "unit",
        "--user",
        "spark",
        "--home",
        "/home/spark",
        "--control",
        "10.0.0.1:8110",
        "--name",
        name,
    )
    assert rendered.returncode == 0, rendered.stderr
    assert rendered.stdout == _fixture(fixture)


def test_render_refuses_a_hostile_user_and_an_unknown_kind(agent):
    assert _run(agent, "render", "sudoers", "nmcli", "--user", "a\nb").returncode != 0
    assert _run(agent, "render", "sudoers", "shell", "--user", "spark").returncode != 0


@pytest.mark.skipif(os.geteuid() == 0, reason="the installer refuses to run as root")
def test_a_dry_run_reports_every_file_and_command_and_touches_nothing(agent, tmp_path):
    ran = _run(
        agent,
        "install",
        "--dry-run",
        "--json",
        "--control",
        "10.0.0.1:8110",
        "--sudoers",
        "nmcli,memory,tuning",
    )
    assert ran.returncode == 0, ran.stderr
    report = json.loads(ran.stdout)
    assert report["ok"] and report["dry_run"]
    writes = {s["target"]: s for s in report["steps"] if s["action"] == "write"}
    unit = next(t for t in writes if t.endswith("/spark-pulse-agent.service"))
    assert writes[unit]["mode"] == "0644"
    commands = [s["target"] for s in report["steps"] if s["action"] == "run"]
    assert any("visudo -cf" in c for c in commands)
    for kind in ("nmcli", "memory", "tuning"):
        assert any(
            "install -m 0440 -o root -g root" in c
            and f"/etc/sudoers.d/.spark-pulse-agent-{kind}.new" in c
            for c in commands
        ), kind
        assert any(
            c.endswith(f"/etc/sudoers.d/spark-pulse-agent-{kind}") and "mv -T" in c
            for c in commands
        ), kind
    # The unit's hash is the hash of the unit the agent renders for that home.
    home = unit.split("/.config/")[0]
    import hashlib

    expected = _run(
        agent,
        "render",
        "unit",
        "--home",
        home,
        "--control",
        "10.0.0.1:8110",
    ).stdout
    assert writes[unit]["sha256"] == hashlib.sha256(expected.encode()).hexdigest()


def test_a_token_is_never_taken_from_an_argument(agent):
    ran = _run(
        agent, "install", "--dry-run", "--control", "a:1", "--token", "sp-join-v1.x.y"
    )
    assert ran.returncode != 0
    assert "SPARK_PULSE_JOIN_TOKEN" in ran.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the installer refuses to run as root")
def test_a_join_without_a_hash_for_this_platform_is_refused(agent):
    ran = _run(
        agent,
        "install",
        "--dry-run",
        "--json",
        "--join",
        "http://127.0.0.1:9",
        "--control",
        "a:1",
        "--enroll-target",
        "a:2",
        "--pin",
        "cGlu",
        "--bundle-sha256",
        "plan9-unknown=" + "a" * 64,
    )
    assert ran.returncode != 0
    report = json.loads(ran.stdout)
    assert not report["ok"]
    assert "refusing to install an unpinned bundle" in report["error"]


@pytest.mark.skipif(os.geteuid() == 0, reason="the installer refuses to run as root")
def test_token_stdin_with_nothing_piped_is_refused_before_anything_is_fetched(agent):
    ran = subprocess.run(
        [
            str(agent),
            "install",
            "--json",
            "--token-stdin",
            "--join",
            "http://127.0.0.1:9",
            "--control",
            "a:1",
            "--enroll-target",
            "a:2",
            "--pin",
            "cGlu",
            "--bundle-sha256",
            "aarch64-unknown-linux-musl="
            + "a" * 64
            + ",x86_64-unknown-linux-musl="
            + "a" * 64,
        ],
        input="",
        capture_output=True,
        text=True,
        env={
            **{k: v for k, v in os.environ.items() if k != "SPARK_PULSE_JOIN_TOKEN"},
            "PATH": _sudo_path(CURRENT_SUDO),
        },
        timeout=60,
    )
    assert ran.returncode != 0
    assert "token" in ran.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="the installer refuses to run as root")
def test_an_ssh_install_names_the_listener_without_a_join(agent):
    """The SSH install's shape: lay out this binary and enrol, no bundle."""
    ran = _run(
        agent,
        "install",
        "--dry-run",
        "--json",
        "--control",
        "10.0.0.1:8110",
        "--enroll-target",
        "10.0.0.1:8111",
        "--pin",
        "cGlu",
        "--name",
        "spark-02",
        "--sudoers",
        "nmcli",
    )
    assert ran.returncode == 0, ran.stderr
    steps = json.loads(ran.stdout)["steps"]
    actions = [s["action"] for s in steps]
    assert "fetch" not in actions and "enrol" in actions
    # The privileged steps come before the enrolment.
    enrol = actions.index("enrol")
    assert any(s["action"] == "run" and "mv -T" in s["target"] for s in steps[:enrol])


@pytest.mark.skipif(os.geteuid() == 0, reason="the installer refuses to run as root")
def test_uninstall_on_a_home_with_no_agent_reports_nothing_found(agent, tmp_path):
    ran = subprocess.run(
        [str(agent), "uninstall", "--json", "--dry-run"],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(tmp_path)},
        timeout=60,
    )
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout)["ok"]


def test_a_failed_render_is_an_error_with_its_reason_not_no_binary(
    monkeypatch, tmp_path
):
    from spark_pulse.agent import agent_render
    from spark_pulse.agent.bundle import MissingAgentBinary

    def missing():
        raise MissingAgentBinary("none")

    monkeypatch.setattr(agent_render.agent_bundle, "host_binary", missing)
    # (the suite's golden fallback wraps ``sudoers``; ask the renderer itself)
    assert agent_render._render(["unit"], "the unit") is None, "no binary is None"

    broken = tmp_path / "spark-pulse-agent"
    broken.write_text("#!/bin/sh\necho 'no such kind' >&2\nexit 7\n")
    broken.chmod(0o755)
    monkeypatch.setattr(agent_render.agent_bundle, "host_binary", lambda: broken)
    with pytest.raises(agent_render.RenderFailed, match="no such kind"):
        agent_render._render(["sudoers", "nmcli", "--user", "spark"], "the drop-in")


def test_a_home_with_an_at_sign_renders_into_the_unit(agent):
    rendered = _run(
        agent,
        "render",
        "unit",
        "--home",
        "/home/alice@corp.example",
        "--control",
        "10.0.0.1:8110",
    )
    assert rendered.returncode == 0, rendered.stderr
    assert (
        "Environment=SPARK_PULSE_AGENT_DIR=/home/alice@corp.example/.local/share/"
        in rendered.stdout
    )
    hostile = _run(
        agent, "render", "unit", "--home", "/home/a%h", "--control", "10.0.0.1:8110"
    )
    assert hostile.returncode != 0
