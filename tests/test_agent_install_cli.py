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


def _run(agent: Path, *args: str, env: dict | None = None):
    return subprocess.run(
        [str(agent), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=60,
    )


@pytest.mark.parametrize("kind", ["nmcli", "memory", "tuning"])
def test_render_sudoers_prints_the_fixture(agent, kind):
    rendered = _run(agent, "render", "sudoers", kind, "--user", "spark")
    assert rendered.returncode == 0, rendered.stderr
    assert rendered.stdout == _fixture(f"sudoers-{kind}")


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


def test_the_shipped_binary_is_what_the_doctor_compares_against(agent):
    """The doctor reads the drop-ins' commands off the agent's own rendering."""
    from spark_pulse.agent.doctor_checks import node

    node._AGENT_RENDERED = None
    expected = node.expected_sudoers_commands()
    assert set(expected) == {"nmcli", "memory", "tuning"}
    assert "/usr/bin/tee /proc/sys/vm/drop_caches" in expected["memory"]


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
        env={k: v for k, v in os.environ.items() if k != "SPARK_PULSE_JOIN_TOKEN"},
        timeout=60,
    )
    assert ran.returncode != 0
    assert "token" in ran.stderr


def test_with_no_agent_to_ask_the_doctor_has_nothing_to_compare_with(monkeypatch):
    """No second copy of the rules: a machine with no agent binary answers
    nothing (and asks again next time), rather than a stale Python copy."""
    from spark_pulse.agent.doctor_checks import node

    calls = []
    monkeypatch.setattr(
        node.agent_render, "sudoers", lambda kind, user: calls.append(kind) or None
    )
    monkeypatch.setattr(node, "_AGENT_RENDERED", None)
    assert node.expected_sudoers_commands() == {}
    assert node.expected_sudoers_commands() == {}
    assert len(calls) == 2, "an absent agent is not cached"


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
    broken.write_text("#!/bin/sh\necho 'no such kind' >&2\nexit 3\n")
    broken.chmod(0o755)
    monkeypatch.setattr(agent_render.agent_bundle, "host_binary", lambda: broken)
    with pytest.raises(agent_render.RenderFailed, match="no such kind"):
        agent_render._render(["sudoers", "nmcli", "--user", "spark"], "the drop-in")


def test_the_doctor_says_why_it_cannot_compare_when_the_render_failed(monkeypatch):
    from spark_pulse.agent import agent_render
    from spark_pulse.agent.doctor_checks import node

    def failing(kind, user):
        raise agent_render.RenderFailed("the binary is for another architecture")

    monkeypatch.setattr(node.agent_render, "sudoers", failing)
    monkeypatch.setattr(node, "_AGENT_RENDERED", None)
    assert node.expected_sudoers_commands() == {}
    assert "another architecture" in node._RENDER_ERROR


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
