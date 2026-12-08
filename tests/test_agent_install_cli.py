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

from spark_pulse.agent import bootstrap
from spark_pulse.agent.bootstrap_probe import NodeCapabilities
from spark_pulse.agent.bundle import MissingAgentBinary, host_binary

FIXTURES = Path(__file__).resolve().parent.parent / "agent" / "tests" / "fixtures"
CAPS = NodeCapabilities(user="spark", uid=1000, home="/home/spark")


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


def test_the_fixtures_are_what_the_python_renderers_write():
    """The Rust renderers are pinned to these files, so these files are pinned
    to the Python ones for as long as both exist."""
    paths = bootstrap.paths_for("user", CAPS)
    assert _fixture("unit-user.service") == bootstrap.render_unit(
        paths, "10.0.0.1:8110"
    )
    assert _fixture("unit-user-named.service") == bootstrap.render_unit(
        paths, "10.0.0.1:8110", node_name="spark-02"
    )
    for kind, render in (
        ("nmcli", bootstrap.render_network_sudoers),
        ("memory", bootstrap.render_memory_sudoers),
        ("tuning", bootstrap.render_tuning_sudoers),
    ):
        assert _fixture(f"sudoers-{kind}") == render("spark"), kind


@pytest.mark.parametrize("kind", ["nmcli", "memory", "tuning"])
def test_render_sudoers_prints_what_the_python_renderer_writes(agent, kind):
    rendered = _run(agent, "render", "sudoers", kind, "--user", "svc.user")
    assert rendered.returncode == 0, rendered.stderr
    expected = {
        "nmcli": bootstrap.render_network_sudoers,
        "memory": bootstrap.render_memory_sudoers,
        "tuning": bootstrap.render_tuning_sudoers,
    }[kind]("svc.user")
    assert rendered.stdout == expected


def test_render_unit_prints_the_python_unit(agent):
    rendered = _run(
        agent,
        "render",
        "unit",
        "--home",
        "/home/spark",
        "--control",
        "10.0.0.1:8110",
        "--name",
        "spark-02",
    )
    assert rendered.returncode == 0, rendered.stderr
    assert rendered.stdout == bootstrap.render_unit(
        bootstrap.paths_for("user", CAPS), "10.0.0.1:8110", node_name="spark-02"
    )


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
    # The unit's hash is the hash of the Python unit for that home.
    home = unit.split("/.config/")[0]
    import hashlib

    expected = bootstrap.render_unit(
        bootstrap.paths_for("user", NodeCapabilities(user="x", uid=1, home=home)),
        "10.0.0.1:8110",
    )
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


def test_the_python_fallback_is_kept_for_five_minutes(monkeypatch):
    from spark_pulse.agent.doctor_checks import node

    calls = []
    monkeypatch.setattr(
        node.agent_render, "sudoers", lambda kind, user: calls.append(kind) or None
    )
    monkeypatch.setattr(node, "_AGENT_RENDERED", None)
    monkeypatch.setattr(node, "_FALLBACK_RENDERED", None)
    first = node.expected_sudoers_commands()
    asked = len(calls)
    assert asked and node.expected_sudoers_commands() is first
    assert len(calls) == asked, "the fallback is not rendered again"
    stamp, held = node._FALLBACK_RENDERED
    monkeypatch.setattr(node, "_FALLBACK_RENDERED", (stamp - 301, held))
    node.expected_sudoers_commands()
    assert len(calls) == 2 * asked, "after five minutes it is asked again"
