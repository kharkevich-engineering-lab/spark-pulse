"""Installing the privileged helper (#250, #361): the control plane's side.

The install itself is ``spark-pulse-agent install-helper`` (Rust, tested against
a scratch root in ``agent/src/helper_install/tests.rs`` and over the compiled
binary in ``agent/tests/install_helper_cli.rs``: ownership, modes, the safety
check, the restore, the switch, the downgrade refusal). What is tested here is
what Python still owns: the arguments it passes, the reading of the JSON the
installer prints into the onboarding report, the order it makes the installer
do things in, and the simulated node answering as the binary does.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from spark_pulse.agent import bootstrap, helper_agent, helper_version
from spark_pulse.agent.bootstrap import BootstrapError
from spark_pulse.agent.bundle import build_bundle, host_target
from spark_pulse.mock.bootstrap_node import SimulatedSession, SudoPolicy
from tests.agent_bootstrap_fixtures import (
    SUDO_PASSWORD,
    USER,
    do_install,
    make_mac,
    make_node,
)

BINARY = b"\x7fELF fake helper"
UNITS = (
    "spark-pulse-helper.service",
    "spark-pulse-helper.socket",
    "spark-pulse-actions.service",
    "spark-pulse-actions.socket",
    "spark-pulse-caches.service",
    "spark-pulse-caches.socket",
)


@pytest.fixture
def helper_build(tmp_path, monkeypatch):
    path = tmp_path / "spark-pulse-helper-built"
    path.write_bytes(BINARY)
    # The version is a file the build left beside the binary, never an exec.
    Path(f"{path}.version").write_text("2.9.1\n")
    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: path)
    return path


@pytest.fixture
def shipped(stand_in_agent_binary, helper_build):
    """The bundle this control plane ships *now*: the helper at ``helper_build``
    as it is when the fixture is read, so a test that changes the file changes
    what the next install carries by building the bundle again."""

    def build():
        return build_bundle(
            target=host_target(),
            binary=stand_in_agent_binary,
            helper=helper_build,
        )

    return build


async def test_a_macs_helper_is_installed_from_a_copy_only_root_can_change(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = make_mac(tmp_path, sudo_password=SUDO_PASSWORD)
    report = await install(agent_server, agent_fleet, node, shipped, offer_sudoers=True)
    assert report.helper["status"] == "installed", report.helper
    assert node.exists("/Library/LaunchDaemons/com.sparkpulse.helper.actions.plist")
    commands = [entry["command"] for entry in node.commands]
    assert any("-o root -g wheel" in c and "installer." in c for c in commands)
    assert any("shasum -a 256 /var/root/" in c for c in commands)
    as_root = [e["command"] for e in node.commands if e["user"] == "root"]
    assert as_root
    assert not [c for c in as_root if "systemctl" in c or "sha256sum" in c]
    root = node.path("/var/root", "root")
    assert not [p for p in root.glob("spark-pulse-installer.*")]

    again = await install(agent_server, agent_fleet, node, shipped)
    assert again.helper["status"] == "unchanged"


def sudoer(tmp_path, **kw):
    return make_node(tmp_path, sudo_password=SUDO_PASSWORD, **kw)


async def install(server, fleet, node, build, **kw):
    kw.setdefault("install_helper", True)
    return await do_install(server, fleet, node, build(), **kw)


async def _login(node, command):
    return await SimulatedSession(node, node.users[USER]).run(command)


# ── The arguments and the reading of the report ─────────────────────────────


def test_the_installer_is_told_the_bundle_and_the_digest_it_is_held_to():
    argv = helper_agent.install_argv(
        "/tmp/agent",
        agent_user="alex",
        bundle="/tmp/b.tar.gz",
        bundle_sha256="ab" * 32,
        force=True,
    )
    assert argv[:2] == ["/tmp/agent", "install-helper"]
    assert argv[argv.index("--agent-user") + 1] == "alex"
    assert argv[argv.index("--bundle") + 1] == "/tmp/b.tar.gz"
    assert argv[argv.index("--bundle-sha256") + 1] == "ab" * 32
    assert "--json" in argv and "--force" in argv and "--dry-run" not in argv
    assert "--dry-run" in helper_agent.install_argv(
        "a", agent_user="u", bundle="b", bundle_sha256="c", dry_run=True
    )


def test_the_installers_json_becomes_the_outcome_the_report_carries():
    report = {
        "ok": False,
        "status": "skipped",
        "reason": "the installed helper (2.9.1) is newer than 2.8.0",
        "steps": ["a"],
        "version": "2.8.0",
        "sha256": "f" * 64,
        "refused": "downgrade",
        "note": "downgrade check skipped: no recorded version on the node",
        "notices": ["updates are unsigned"],
        "answers": [{"unit": "u", "answered": True, "detail": ""}],
        "reasons": [],
        "dry_run": False,
    }
    outcome = helper_agent.outcome_of(report, code=1)
    assert outcome["status"] == "skipped" and outcome["refused"] == "downgrade"
    assert outcome["version"] == "2.8.0" and outcome["steps"] == ["a"]
    assert outcome["note"].startswith("downgrade check skipped")
    assert outcome["notices"] == ["updates are unsigned"]
    assert "reasons" not in outcome, "empty lists are left out"


def test_an_installer_that_printed_nothing_is_a_failed_outcome_saying_why():
    assert helper_agent.parse_report("") is None
    assert helper_agent.parse_report("[1]") is None
    assert helper_agent.parse_report('{"no": "status"}') is None
    gone = helper_agent.outcome_of(
        None, code=2, stderr="error: unrecognized subcommand 'install-helper'"
    )
    assert gone["status"] == "failed"
    assert "does not know `install-helper`" in gone["reason"]
    assert "exit 2" in gone["reason"]


def test_the_control_agents_user_comes_from_its_unit():
    ran = []

    def systemctl(argv, **_kw):
        ran.append(argv)
        return Mock(returncode=0, stdout="alex\n")

    assert helper_agent.control_agent_user(systemctl) == "alex"
    assert ran[0][:2] == ["systemctl", "show"]


# ── Onboarding a peer, over a simulated node ────────────────────────────────


async def test_both_helper_units_are_installed_root_owned(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "installed", report.helper
    for unit in UNITS:
        assert node.exists(f"/etc/systemd/system/{unit}")
        if unit.endswith(".socket"):  # the services are socket-activated
            assert node.units[unit].enabled and node.units[unit].active
    assert (
        node.read("/etc/spark-pulse/helper.toml").decode()
        == "agent_uid = 1000\nallow_unsigned_updates = true\n"
    )
    link = node.path(bootstrap.HELPER_BINARY, USER)
    assert link.is_symlink()
    assert link.resolve().read_bytes() == BINARY
    assert link.readlink().name.startswith("spark-pulse-helper-")
    assert node.read("/etc/spark-pulse/helper.version").decode().strip() == "2.9.1"

    # The agent user can write none of it, and owns the staging directory.
    for path in (
        bootstrap.HELPER_BINARY,
        "/etc/spark-pulse/helper.toml",
        "/etc/spark-pulse",
        *(f"/etc/systemd/system/{u}" for u in UNITS),
    ):
        assert not (await _login(node, f"test -w {path}")).ok, path
    stage = "/var/lib/spark-pulse/helper-stage"
    assert (await _login(node, f"test -w {stage}")).ok
    assert (await _login(node, f"stat -c %a {stage}")).stdout.strip() == "700"
    assert node.owners[stage] == USER


async def test_the_installer_and_the_bundle_are_removed_from_the_node_afterwards(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    staging = node.path(f"{node.home(USER)}/.cache/spark-pulse/bootstrap", USER)
    left = list(staging.iterdir()) if staging.exists() else []
    assert [p.name for p in left if "helper-bundle" in p.name] == []
    assert [p.name for p in left if p.name.startswith("spark-pulse-agent-")] == []


async def test_the_installer_runs_as_root_with_the_digest_of_the_bundle_it_was_sent(
    agent_server, agent_fleet, tmp_path, shipped
):
    import hashlib

    node = sudoer(tmp_path)
    bundle = shipped()
    await do_install(agent_server, agent_fleet, node, bundle, install_helper=True)
    ran = [
        e["command"]
        for e in node.commands
        if "install-helper" in e["command"] and e["command"].startswith("sudo ")
    ]
    assert ran, node.commands
    for command in ran:
        assert "--bundle-sha256 " + hashlib.sha256(bundle.data).hexdigest() in command
        assert f"--agent-user {USER}" in command
        assert "--force" not in command


async def test_a_second_install_changes_nothing(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "unchanged"
    later = [e["command"] for e in node.commands[mark:]]
    assert not any("systemctl" in c and " stop " in c for c in later)
    assert not any("enable --now spark-pulse-helper" in c for c in later)


def assert_stopped_together_then_sockets_started(commands):
    """The executed order: sockets and services stop in one command, then only
    the sockets start (never a restart of a service beside its socket)."""
    systemctl = [c for c in commands if "systemctl" in c and "spark-pulse-" in c]
    assert not any(
        "try-restart" in c or (" restart " in c and "helper" in c) for c in systemctl
    )
    stop = next(
        i
        for i, c in enumerate(systemctl)
        if " stop " in c and ".socket" in c and ".service" in c
    )
    for unit in ("helper", "actions", "caches"):
        assert f"spark-pulse-{unit}.socket" in systemctl[stop]
        assert f"spark-pulse-{unit}.service" in systemctl[stop]
    start = next(
        i
        for i, c in enumerate(systemctl)
        if i > stop and " start " in c and ".socket" in c
    )
    assert ".service" not in systemctl[start]
    assert stop < start


async def test_a_new_binary_replaces_the_old_and_restarts_the_units_through_their_sockets(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    helper_build.write_bytes(BINARY + b" v2")
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "installed"
    assert (
        node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes().endswith(b"v2")
    )
    assert_stopped_together_then_sockets_started(
        [e["command"] for e in node.commands[mark:]]
    )


async def test_a_changed_agent_uid_restarts_the_units(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    node.users[USER].uid = 1234
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "installed"
    assert (
        node.read("/etc/spark-pulse/helper.toml").decode()
        == "agent_uid = 1234\nallow_unsigned_updates = true\n"
    )
    assert_stopped_together_then_sockets_started(
        [e["command"] for e in node.commands[mark:]]
    )


async def test_an_unhealthy_helper_is_repaired_not_left_alone(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    node.units["spark-pulse-actions.socket"].enabled = False
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.helper["status"] == "installed"
    assert node.units["spark-pulse-actions.socket"].enabled


async def test_a_newer_installed_helper_is_not_downgraded_and_the_hint_names_force(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    helper_build.write_bytes(b"older build")
    Path(f"{helper_build}.version").write_text("2.8.0\n")
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "skipped"
    assert report.helper["refused"] == "downgrade"
    assert "newer" in report.helper["reason"]
    assert node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes() == BINARY
    hint = next(c for c in report.concessions if c.capability == "helper").cost
    assert "force_helper" in hint


async def test_force_replaces_a_newer_helper(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    helper_build.write_bytes(b"older build")
    Path(f"{helper_build}.version").write_text("2.8.0\n")
    report = await install(agent_server, agent_fleet, node, shipped, force_helper=True)
    assert report.helper["status"] == "installed", report.helper
    assert node.read("/etc/spark-pulse/helper.version").decode().strip() == "2.8.0"
    assert any("--force" in e["command"] for e in node.commands)


async def test_no_helper_binary_is_ever_executed_to_learn_a_version(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    helper_build.write_bytes(BINARY + b" v2")
    await install(agent_server, agent_fleet, node, shipped)

    assert node.helper_executions == 0
    assert not any(
        "--version" in e["command"] and "spark-pulse-helper" in e["command"]
        for e in node.commands
    )
    assert node.read("/etc/spark-pulse/helper.version").decode().strip() == "2.9.1"


async def test_an_unrecorded_installed_version_proceeds_and_is_a_concession(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    node.path("/etc/spark-pulse/helper.version", USER).unlink()
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "installed"
    assert any(
        c.capability == "helper" and "no recorded version" in c.detail
        for c in report.concessions
    )


async def test_a_reinstall_keeps_an_explicit_false_for_unsigned_updates(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    """Root's switch (#356): every install writes it `true`, and one root set to
    `false` stays `false` through the next install."""
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    assert b"allow_unsigned_updates = true" in node.read("/etc/spark-pulse/helper.toml")
    node.path("/etc/spark-pulse/helper.toml", "root").write_text(
        "agent_uid = 1000\nallow_unsigned_updates = false\n"
    )
    helper_build.write_bytes(BINARY + b" v2")  # something to install
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper["status"] == "installed", report.helper
    assert (
        node.read("/etc/spark-pulse/helper.toml").decode()
        == "agent_uid = 1000\nallow_unsigned_updates = false\n"
    )


async def test_an_unparseable_switch_on_a_peer_is_a_structured_refusal(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, shipped)
    node.path("/etc/spark-pulse/helper.toml", "root").write_text(
        "agent_uid = 1000\nallow_unsigned_updates = nope\n"
    )
    helper_build.write_bytes(BINARY + b" v2")
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.helper.get("refused") == "invalid_switch", report.helper
    assert "neither true nor false" in report.helper["reason"]
    assert b"nope" in node.read("/etc/spark-pulse/helper.toml")  # untouched


async def test_superseded_binaries_are_pruned_keeping_current_and_previous(
    agent_server, agent_fleet, tmp_path, shipped, helper_build
):
    node = sudoer(tmp_path)
    directory = node.path(str(PurePosixPath(bootstrap.HELPER_BINARY).parent), USER)
    for blob in (b" v2", b" v3", b" v4"):
        helper_build.write_bytes(BINARY + blob)
        await install(agent_server, agent_fleet, node, shipped)
    left = sorted(n for n in os.listdir(directory) if n != "spark-pulse-helper")
    assert len(left) == 2, left  # current + the previous link target
    assert node.path(bootstrap.HELPER_BINARY, USER).readlink().name in left


# ── What does not install ───────────────────────────────────────────────────


async def test_a_node_with_no_root_reports_skipped_and_still_onboards(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="none"))
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.connected
    assert report.helper["status"] == "skipped"
    assert report.helper["reason"]
    assert not node.exists("/etc/spark-pulse/helper.toml")
    assert any(c.capability == "helper" for c in report.concessions)


async def test_an_architecture_with_no_helper_build_is_skipped(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: None)
    node = sudoer(tmp_path)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, install_helper=True
    )

    assert report.connected
    assert report.helper["status"] == "skipped"
    assert "no helper build" in report.helper["reason"]


async def test_a_bundle_shipped_without_its_helper_is_skipped_with_the_reason(
    agent_server, agent_fleet, tmp_path, helper_build, stand_in_agent_binary
):
    bundle = dataclasses.replace(
        build_bundle(target=host_target(), binary=stand_in_agent_binary),
        helper_error="the helper's signature did not verify",
    )
    report = await do_install(
        agent_server, agent_fleet, sudoer(tmp_path), bundle, install_helper=True
    )
    assert report.helper["status"] == "skipped"
    assert "signature did not verify" in report.helper["reason"]


async def test_the_helper_is_not_installed_unless_asked(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    report = await install(
        agent_server, agent_fleet, node, shipped, install_helper=False
    )
    assert report.helper == {}
    assert not node.exists("/etc/spark-pulse/helper.toml")


async def test_no_sudo_is_needed_when_there_is_no_helper_to_install(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from tests.agent_bootstrap_fixtures import sudo_elevations

    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: None)
    node = make_node(tmp_path)  # the Spark: needs no elevation at all
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, install_helper=True
    )

    assert report.helper["status"] == "skipped"
    assert sudo_elevations(node) == [] and node.sudo_prompts == 0


async def test_a_root_login_is_refused_so_no_helper_is_ever_handed_to_root(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path, uid=0)
    with pytest.raises(BootstrapError, match="login user is root"):
        await install(agent_server, agent_fleet, node, shipped)
    assert not node.exists("/etc/spark-pulse/helper.toml")


async def test_the_helper_install_never_raises_on_a_transport_error(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    node = sudoer(tmp_path)
    real = SimulatedSession.upload

    async def flaky(self, data, path, **kw):
        if "helper-bundle" in path:
            raise ConnectionResetError("the session dropped")
        return await real(self, data, path, **kw)

    monkeypatch.setattr(SimulatedSession, "upload", flaky)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "session dropped" in report.helper["reason"]
    hint = next(c for c in report.concessions if c.capability == "helper").cost
    assert "force_helper" not in hint


async def test_an_unknown_target_is_skipped_not_raised(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    def boom(*_a, **_k):
        raise BootstrapError("no agent build for this machine")

    monkeypatch.setattr(bootstrap, "_helper_build", boom)
    report = await do_install(
        agent_server, agent_fleet, sudoer(tmp_path), agent_bundle, install_helper=False
    )
    assert not report.helper  # install_helper off: untouched
    # Called directly, the guard turns the error into a failed outcome.
    await bootstrap._install_helper(
        None,
        None,
        Mock(uid=1000, machine="x"),
        Mock(scope="user"),
        report,
        None,
        "",
        False,
    )
    assert report.helper["status"] == "failed"
    assert "no agent build" in report.helper["reason"]


async def test_a_sudo_declined_midway_is_failed_and_says_so(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner, SudoDeclined

    real = PrivilegedRunner.run

    async def run(self, command, *, why, timeout=60.0, stdin=None):
        if "install-helper" in command:
            raise SudoDeclined(why, "the policy changed")
        return await real(self, command, why=why, timeout=timeout, stdin=stdin)

    monkeypatch.setattr(PrivilegedRunner, "run", run)
    report = await install(agent_server, agent_fleet, sudoer(tmp_path), shipped)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "root was declined" in report.helper["reason"]


async def test_an_installer_too_old_for_the_command_is_a_failed_helper_not_a_failed_onboarding(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.mock import bootstrap_node
    from spark_pulse.mock.bootstrap_node import RunResult

    async def old(self):
        return RunResult(2, "", "error: unrecognized subcommand 'install-helper'")

    monkeypatch.setattr(bootstrap_node._SimulatedHelperInstaller, "run", old)
    report = await install(agent_server, agent_fleet, sudoer(tmp_path), shipped)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "does not know `install-helper`" in report.helper["reason"]


# ── Versions: the doctor's reading of what a node runs ──────────────────────


def test_a_version_part_above_u64_is_not_a_version_as_in_the_agent():
    # The agent reads every number as u64 and calls anything above it not a
    # version, so the downgrade check is skipped there; this side must agree.
    huge = "99999999999999999999.0.0"
    assert helper_version.parse_version(huge) is None
    assert helper_version.parse_version("1.0.0-rc.99999999999999999999") is None
    assert not helper_version.refuses_downgrade(huge, "1.0.0")
    assert helper_version.parse_version("18446744073709551615.0.0") is not None


async def test_sudo_is_checked_for_every_step_before_the_first_runs_and_again_for_the_real_ones(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    asked: list[str] = []
    real = PrivilegedRunner.can

    def can(self, command):
        asked.append(command)
        return real(self, command)

    monkeypatch.setattr(PrivilegedRunner, "can", can)
    report = await install(agent_server, agent_fleet, sudoer(tmp_path), shipped)
    assert report.helper["status"] == "installed", report.helper
    # Up front, in the shape ``mktemp`` makes; then for the directory it made.
    placeholder = [c for c in asked if ".XXXXXX" in c]
    real = [
        c for c in asked if ".XXXXXX" not in c and not c.startswith("spark-pulse-agent")
    ]
    first_real = asked.index(real[0])
    assert all(asked.index(c) < first_real for c in placeholder), asked
    assert placeholder[0].startswith("mktemp -d"), asked
    for verb in ("install -m 0755", "sha256sum", "rm -rf"):
        assert any(c.startswith(verb) for c in placeholder), (verb, asked)
        assert any(c.startswith(verb) for c in real), (verb, asked)
    assert any(" install-helper " in c for c in placeholder)
    assert any(" install-helper " in c for c in real)


async def test_a_command_root_cannot_run_skips_the_helper_and_removes_what_was_made(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    real = PrivilegedRunner.can
    monkeypatch.setattr(
        PrivilegedRunner,
        "can",
        lambda self, command: (
            False if command.startswith("sha256sum") else real(self, command)
        ),
    )
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.connected
    assert report.helper["status"] == "skipped"
    assert "no root to" in report.helper["reason"]
    assert not any(
        " install-helper " in e["command"] and e["command"].startswith("sudo ")
        for e in node.commands
    )
    assert not any(e["command"].startswith("sudo mktemp") for e in node.commands)
    var_lib = node.path("/var/lib", "root")
    left = [p.name for p in var_lib.iterdir()] if var_lib.exists() else []
    assert not [n for n in left if n.startswith("spark-pulse-installer.")]


async def test_a_sudo_policy_that_allows_only_mktemp_makes_no_directory(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    # Only the first step is allowed: the steps after it would be refused with
    # a root-owned directory already made, so none of them starts.
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    real = PrivilegedRunner.can
    monkeypatch.setattr(
        PrivilegedRunner,
        "can",
        lambda self, command: (
            command.startswith("mktemp -d") or real(self, command)
            if " install-helper " not in command
            and not command.startswith(("install ", "sha256sum ", "rm -rf "))
            else False
        ),
    )
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.helper["status"] == "skipped", report.helper
    assert "no root to" in report.helper["reason"]
    assert not any("mktemp" in e["command"] for e in node.commands)
    var_lib = node.path("/var/lib", "root")
    left = [p.name for p in var_lib.iterdir()] if var_lib.exists() else []
    assert not [n for n in left if n.startswith("spark-pulse-installer.")]


async def test_a_step_refused_after_the_directory_exists_still_removes_it(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    real = PrivilegedRunner.can
    monkeypatch.setattr(
        PrivilegedRunner,
        "can",
        lambda self, command: (
            False
            if command.startswith("sha256sum") and ".XXXXXX" not in command
            else real(self, command)
        ),
    )
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.helper["status"] == "skipped", report.helper
    assert any("mktemp" in e["command"] for e in node.commands)
    var_lib = node.path("/var/lib", "root")
    left = [p.name for p in var_lib.iterdir()] if var_lib.exists() else []
    assert not [n for n in left if n.startswith("spark-pulse-installer.")]


def test_a_sudoers_wildcard_rule_covers_a_command_it_matches():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/install *", "/usr/bin/sha256sum"),
    )
    # The installer asks in bare names; sudo -l reports absolute paths.
    assert sudo.free_for("install -m 0755 -o root -g root /tmp/a /var/lib/x/b")
    assert not sudo.free_for("rm -rf /var/lib/x")
    assert sudo.free_for("sha256sum /var/lib/x/b")
    assert not sudo.free_for("sha256sum2 /x")
    assert sudo.free_for("/usr/bin/install -m 0755 a b")
    assert not sudo.free_for("/usr/bin/rm -rf /")
    assert sudo.free_for("/usr/bin/sha256sum /x")  # a bare path is any arguments
    assert not sudo.free_for("/usr/bin/installer a")  # the rule's ``*`` follows a space


def test_a_sudoers_rule_matches_the_way_sudoers_does():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    def sudo(*rules):
        return SudoCapability(present=True, permitted=True, passwordless_commands=rules)

    # Arguments: fnmatch over the joined string, so ``*`` spans spaces and slashes.
    rule = sudo("/usr/bin/install -m 0755 /tmp/* /var/lib/x/b")
    assert rule.free_for("install -m 0755 /tmp/a /var/lib/x/b")
    assert rule.free_for("install -m 0755 /tmp/a/b /var/lib/x/b")
    assert not rule.free_for("install -m 0644 /tmp/a /var/lib/x/b")
    assert not rule.free_for("install -m 0755 /tmp/a")
    # ``?`` and ``[...]`` are wildcards.
    classes = sudo("/usr/bin/ls [ab]? *")
    assert classes.free_for("ls a1 x")
    assert not classes.free_for("ls c1 x")
    # A rule with no arguments allows any; ``""`` allows none.
    assert sudo("/usr/bin/ls").free_for("ls -la /")
    none = sudo('/usr/bin/ls ""')
    assert none.free_for("ls") and not none.free_for("ls -la")
    # The command path: a wildcard never matches ``/``.
    paths = sudo("/usr/bin/*")
    assert paths.free_for("/usr/bin/who")
    assert not paths.free_for("/usr/bin/X11/xterm")
    # A bare path with a wildcard still matches (any arguments).
    assert sudo("/usr/local/bin/spark-*").free_for("/usr/local/bin/spark-agent x y")


def test_a_pattern_python_cannot_read_is_a_no_not_a_crash():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/[z-a]x", "/usr/bin/ls [z-a]"),
    )
    assert sudo.free_for("/usr/bin/ls q") is False
    assert sudo.free_for("/usr/bin/zx") is False


def test_a_bare_name_is_rewritten_only_when_the_rules_name_matches_it():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/install", "/usr/bin/spark-*"),
    )
    assert sudo.free_for("install a b")
    assert sudo.free_for("spark-agent x")
    assert not sudo.free_for("rm -rf /x")


def test_the_argv0_rewrite_follows_the_parsed_argv_not_the_raw_text():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/tee /etc/x",),
    )
    assert sudo.free_for("'tee' /etc/x")  # quoted name: raw length differs
    assert sudo.free_for('"tee"   /etc/x')
    assert not sudo.free_for("'tee' /etc/y")


async def test_a_removal_refused_for_the_real_directory_is_skipped_and_names_it(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    real = PrivilegedRunner.can
    monkeypatch.setattr(
        PrivilegedRunner,
        "can",
        lambda self, command: (
            False
            if command.startswith("rm -rf") and ".XXXXXX" not in command
            else real(self, command)
        ),
    )
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.helper["status"] == "skipped", report.helper
    assert "/var/lib/spark-pulse-installer." in report.helper["reason"]
    assert "refused to remove the directory" in report.helper["reason"]
    assert "no root to" not in report.helper["reason"]


def test_a_part_of_thousands_of_digits_is_not_a_version_and_does_not_raise():
    assert helper_version.parse_version("1." + "9" * 5000 + ".0") is None
    assert helper_version.parse_version("1.0.0rc" + "9" * 5000) is None
    # Leading zeros are not length.
    assert helper_version.parse_version("1.000000000000000000000002.0") is not None


async def test_root_copy_that_cannot_be_removed_is_a_concession_naming_it(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner

    real = PrivilegedRunner.run

    async def run(self, command, *, why, timeout=60.0, stdin=None):
        if command.startswith("rm -rf /var/lib/spark-pulse-installer."):
            raise bootstrap.BootstrapError("sudo went away")
        return await real(self, command, why=why, timeout=timeout, stdin=stdin)

    monkeypatch.setattr(PrivilegedRunner, "run", run)
    report = await install(agent_server, agent_fleet, sudoer(tmp_path), shipped)
    assert report.helper["status"] == "installed", report.helper
    left = [c for c in report.concessions if "left on the node" in c.detail]
    assert left and "sudo rm -rf /var/lib/spark-pulse-installer." in left[0].cost


def test_the_downgrade_rule():
    refuses = helper_version.refuses_downgrade
    assert refuses("spark-pulse-helper 2.10.0", "2.9.1")
    assert not refuses("spark-pulse-helper 2.9.0", "2.9.1")
    assert not refuses("spark-pulse-helper 2.9.1", "2.9.1")
    assert not refuses("garbled", "2.9.1")


def test_versions_are_compared_padded():
    refuses = helper_version.refuses_downgrade
    assert not refuses("2.9", "2.9.0") and not refuses("2.9.0", "2.9")
    assert refuses("2.9.1", "2.9")


def test_dev_and_pre_release_versions_order_as_pep_440():
    refuses = helper_version.refuses_downgrade
    assert refuses("2.6.0.dev3", "2.6.0.dev2")
    assert not refuses("2.6.0.dev2", "2.6.0.dev3")
    assert not refuses("2.6.0.dev9", "2.6.0a1")
    assert refuses("2.6.0rc1", "2.6.0b9")
    assert refuses("2.6.0", "2.6.0rc9")
    assert not refuses("2.6.0rc1", "2.6.0")
    assert not refuses("2.6.0-rc.1", "2.6.0rc1")  # the same release, two spellings
    assert not refuses("2.6.0rc1", "2.6.0-rc.1")
    assert refuses("spark-pulse-helper 2.6.0-rc.2", "2.6.0rc1")


@pytest.mark.parametrize(
    "text",
    ["2.6.0.devx", "2.6.0-banana", "garbled", "2.6.0.dev3x", ""],
)
def test_unrecognised_text_after_the_numbers_is_not_a_version(text):
    assert helper_version.parse_version(text) is None
    assert not helper_version.refuses_downgrade(text, "1.0.0")


def test_trailing_text_after_a_whole_version_is_ignored():
    parse = helper_version.parse_version
    assert parse("2.6.0 junk") == parse("2.6.0")
    assert parse("spark-pulse-helper 2.6.0.dev3 (build 1)")


@pytest.mark.parametrize("printed", ["2.6.0.dev3", "2.6.0-rc.1", "2.6.0rc1", "2.6.0"])
def test_build_helper_keeps_the_whole_version_token(tmp_path, printed):
    import subprocess

    from spark_pulse.agent.bundle import helper_version_of

    script = (Path(__file__).parent.parent / "scripts" / "build-helper.sh").read_text()
    line = next(
        row
        for row in script.splitlines()
        if row.strip().startswith('"$BUILT" --version')
    )
    fake = tmp_path / "helper"
    fake.write_text(f"#!/bin/sh\necho 'spark-pulse-helper {printed}'\n")
    fake.chmod(0o755)
    out = tmp_path / "out.version"
    # The script's own pipeline (it sits inside a single-quoted bash -c, so a
    # backslash-dollar there is a literal dollar), with the output path swapped.
    pipeline = line.strip().rstrip("\\").strip() + f" > {out}"
    subprocess.run(
        ["bash", "-c", pipeline],
        check=True,
        env={"BUILT": str(fake), "PATH": "/usr/bin:/bin"},
    )
    assert out.read_text().strip() == printed
    binary = tmp_path / "bin"
    Path(f"{binary}.version").write_text(out.read_text())
    assert helper_version_of(binary) == printed


def test_the_agent_installer_has_one_helper_install_and_restarts_through_sockets():
    root = Path(__file__).parent.parent / "agent/src"
    installer = (root / "helper_install.rs").read_text()
    assert "try-restart" not in installer
    stop = installer.index('"stop"')
    start = installer.index('"start"')
    assert stop < start
    assert "wait_stopped" in installer and "check_answers" in installer
    # The join's `--helper` hands the bundle to it rather than carrying a copy.
    join = (root / "install.rs").read_text()
    assert "prepare_helper" not in join and "finish_helper" not in join
    assert "install-helper" in join


def test_build_helper_is_valid_shell():
    import subprocess

    script = Path(__file__).parent.parent / "scripts" / "build-helper.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)


def test_helper_install_py_is_gone():
    assert not (
        Path(__file__).parent.parent / "spark_pulse/agent/helper_install.py"
    ).exists()


async def test_root_runs_a_copy_it_owns_after_checking_its_digest(
    agent_server, agent_fleet, tmp_path, shipped
):
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)
    assert report.helper["status"] == "installed", report.helper
    sudo_ran = [e["command"] for e in node.commands if e["command"].startswith("sudo ")]
    run = next(c for c in sudo_ran if " install-helper " in c)
    assert "-p '' /var/lib/spark-pulse-installer." in run, run
    assert any("sha256sum /var/lib/spark-pulse-installer." in c for c in sudo_ran)
    assert f"'' {node.home(USER)}" not in run, "root never execs the uploaded file"
    var_lib = node.path("/var/lib", "root")
    left = [p.name for p in var_lib.iterdir()] if var_lib.exists() else []
    assert not [n for n in left if n.startswith("spark-pulse-installer.")]


async def test_an_installer_that_changed_before_root_copied_it_is_refused(
    agent_server, agent_fleet, tmp_path, shipped, monkeypatch
):
    from spark_pulse.mock.bootstrap_node import RunResult

    real = SimulatedSession._cmd_sha256sum

    async def swapped(self, parts, stdin, as_root):
        done = await real(self, parts, stdin, as_root)
        if "spark-pulse-installer." in " ".join(parts):
            return RunResult(0, f"{'0' * 64}  {parts[-1]}\n", "")
        return done

    monkeypatch.setattr(SimulatedSession, "_cmd_sha256sum", swapped)
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, shipped)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "changed on the node" in report.helper["reason"]
    assert not any(
        " install-helper " in e["command"] and e["command"].startswith("sudo ")
        for e in node.commands
    )
    assert not node.exists("/etc/spark-pulse/helper.toml")


def test_a_negated_class_with_a_leading_bracket_is_not_cut_short():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/ls [!]a]", "/usr/bin/cat []a]"),
    )
    assert sudo.free_for("ls b")
    assert not sudo.free_for("ls a")
    assert not sudo.free_for("ls ]")
    assert sudo.free_for("cat ]") and sudo.free_for("cat a")
    assert not sudo.free_for("cat b")
    # An escaped first member is a member, not the closing bracket.
    escaped = SudoCapability(
        present=True, permitted=True, passwordless_commands=("/usr/bin/ls [\\]a]",)
    )
    assert escaped.free_for("ls ]") and escaped.free_for("ls a")
    assert not escaped.free_for("ls b")


def test_a_backslash_in_a_rule_is_an_escape():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    def sudo(*rules):
        return SudoCapability(present=True, permitted=True, passwordless_commands=rules)

    # ``sudo -l`` prints a comma and a space in an argument as ``\,`` and ``\ ``.
    rule = sudo("/usr/bin/echo a\\,b", "/usr/bin/touch my\\ file")
    assert rule.free_for("echo a,b")
    assert not rule.free_for("echo a\\\\,b")
    assert rule.free_for("touch 'my file'")
    # An escaped wildcard is that character only.
    assert sudo("/usr/bin/echo \\*").free_for("echo '*'")
    assert not sudo("/usr/bin/echo \\*").free_for("echo abc")
    # An escaped space in the command's own path does not end it.
    assert sudo("/opt/my\\ tool/run x").free_for("'/opt/my tool/run' x")


def test_arguments_are_compared_as_sudo_sees_them_after_unquoting():
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    sudo = SudoCapability(
        present=True,
        permitted=True,
        passwordless_commands=("/usr/bin/tee /etc/x",),
    )
    assert sudo.free_for("tee '/etc/x'")
    assert sudo.free_for('tee "/etc/x"')
    assert not sudo.free_for("tee '/etc/x y'")
    assert not sudo.free_for("tee /etc/x y")


def test_a_doubled_backslash_in_a_rule_is_one_literal_backslash():
    """#483: ``sudo -l`` prints a literal backslash in an argument as ``\\\\``."""
    from spark_pulse.agent.bootstrap_probe import SudoCapability

    # The rule as ``sudo -l`` prints it: /usr/bin/echo a\\b
    rule = SudoCapability(
        present=True, permitted=True, passwordless_commands=("/usr/bin/echo a\\\\b",)
    )
    assert rule.free_for("echo 'a\\b'")
    assert not rule.free_for("echo ab")
    assert not rule.free_for("echo 'a\\\\b'")
    # An escaped backslash does not escape what follows it: the ``*`` stays a
    # wildcard.
    star = SudoCapability(
        present=True, permitted=True, passwordless_commands=("/usr/bin/echo a\\\\*",)
    )
    assert star.free_for("echo 'a\\xyz'")
    assert not star.free_for("echo axyz")
