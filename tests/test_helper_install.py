"""Installing the privileged helper as root units (#250), over a simulated node.

The node's filesystem is real and its systemd is simulated, so what is asserted
is what landed where, who may write it, and what a second run does. The helper
binary is a few bytes: nothing here executes it.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from spark_pulse.agent import bootstrap, helper_install
from spark_pulse.agent.bootstrap import BootstrapError
from spark_pulse.mock.bootstrap_node import SimulatedSession, SudoPolicy
from tests.agent_bootstrap_fixtures import (
    SUDO_PASSWORD,
    USER,
    do_install,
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


def sudoer(tmp_path, **kw):
    return make_node(tmp_path, sudo_password=SUDO_PASSWORD, **kw)


async def install(server, fleet, node, bundle, **kw):
    kw.setdefault("install_helper", True)
    return await do_install(server, fleet, node, bundle, **kw)


async def test_both_helper_units_are_installed_root_owned(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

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

    # What the installer's own post-check asserts, asserted again: the agent
    # user can write none of it, and owns the staging directory at 0700.
    for path in (
        bootstrap.HELPER_BINARY,
        "/etc/spark-pulse/helper.toml",
        "/etc/spark-pulse",
        *(f"/etc/systemd/system/{u}" for u in UNITS),
    ):
        assert not (await _login(node, f"test -w {path}")).ok, path
    stage = helper_install.STAGE_DIR
    assert (await _login(node, f"test -w {stage}")).ok
    assert (await _login(node, f"stat -c %a {stage}")).stdout.strip() == "700"
    assert node.owners[stage] == USER


async def _login(node, command):
    session = await _session(node)
    return await session.run(command)


async def _session(node):
    from spark_pulse.mock.bootstrap_node import SimulatedSession

    return SimulatedSession(node, node.users[USER])


async def test_a_second_install_changes_nothing(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "unchanged"
    later = [e["command"] for e in node.commands[mark:]]
    assert not any("spark-pulse-helper" in c and "install" in c for c in later)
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


async def test_a_new_binary_replaces_the_old_and_restarts_the_services(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    helper_build.write_bytes(BINARY + b" v2")
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed"
    assert (
        node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes().endswith(b"v2")
    )
    assert_stopped_together_then_sockets_started(
        [e["command"] for e in node.commands[mark:]]
    )


async def test_a_newer_installed_helper_is_not_downgraded(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    helper_build.write_bytes(b"older build")
    Path(f"{helper_build}.version").write_text("2.8.0\n")
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "skipped"
    assert "newer" in report.helper["reason"]
    assert node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes() == BINARY
    hint = next(c for c in report.concessions if c.capability == "helper").cost
    assert "force_helper" in hint


async def test_no_helper_binary_is_ever_executed_to_learn_a_version(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    ran = []
    real = helper_install.subprocess.run
    monkeypatch.setattr(
        helper_install.subprocess,
        "run",
        lambda argv, *a, **k: ran.append(argv) or real(argv, *a, **k),
    )
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    helper_build.write_bytes(BINARY + b" v2")
    await install(agent_server, agent_fleet, node, agent_bundle)

    assert ran == []
    assert node.helper_executions == 0
    assert not any(
        "--version" in e["command"] and "spark-pulse-helper" in e["command"]
        for e in node.commands
    )
    assert node.read("/etc/spark-pulse/helper.version").decode().strip() == "2.9.1"


async def test_an_unrecorded_installed_version_proceeds_and_says_so(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.path("/etc/spark-pulse/helper.version", USER).unlink()
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed"
    assert any(
        "downgrade check skipped: no recorded version" in c.detail
        for c in report.concessions
    )


async def test_the_helper_install_never_raises_on_a_transport_error(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    node = sudoer(tmp_path)
    real = SimulatedSession.run

    async def flaky(self, command, *a, **k):
        if command.startswith("id -gn"):
            raise ConnectionResetError("the session dropped")
        return await real(self, command, *a, **k)

    monkeypatch.setattr(SimulatedSession, "run", flaky)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "failed"
    assert "session dropped" in report.helper["reason"]
    assert any(c.capability == "helper" for c in report.concessions)
    hint = next(c for c in report.concessions if c.capability == "helper").cost
    assert "force_helper" not in hint


async def test_an_unknown_target_is_skipped_not_raised(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    def boom(*_a, **_k):
        raise BootstrapError("no agent build for this machine")

    monkeypatch.setattr(bootstrap, "_helper_build", boom)
    report = await install(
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


async def test_superseded_binaries_are_pruned_keeping_current_and_previous(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    directory = node.path(str(PurePosixPath(bootstrap.HELPER_BINARY).parent), USER)
    for blob in (b" v2", b" v3", b" v4"):
        helper_build.write_bytes(BINARY + blob)
        await install(agent_server, agent_fleet, node, agent_bundle)
    left = sorted(n for n in os.listdir(directory) if n != "spark-pulse-helper")
    assert len(left) == 2, left  # current + the previous link target
    link = node.path(bootstrap.HELPER_BINARY, USER).readlink().name
    assert link in left


def test_stale_binaries_are_chosen_purely():
    plan = plan_for()
    keep = PurePosixPath(plan.versioned_path).name
    names = [
        keep,
        "spark-pulse-helper",
        "spark-pulse-helper-aaaaaaaaaaaa",
        "spark-pulse-helper-bbbbbbbbbbbb",
        "unrelated",
    ]
    stale = plan.stale_binaries(names, "spark-pulse-helper-aaaaaaaaaaaa")
    assert [PurePosixPath(p).name for p in stale] == ["spark-pulse-helper-bbbbbbbbbbbb"]


async def test_a_node_with_no_root_reports_skipped_and_still_onboards(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="none"))
    report = await install(agent_server, agent_fleet, node, agent_bundle)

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
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.connected
    assert report.helper["status"] == "skipped"
    assert "no helper build" in report.helper["reason"]


async def test_the_helper_is_not_installed_unless_asked(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    report = await install(
        agent_server, agent_fleet, node, agent_bundle, install_helper=False
    )
    assert report.helper == {}
    assert not node.exists("/etc/spark-pulse/helper.toml")


async def test_a_writable_helper_path_fails_the_post_check_not_the_onboarding(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    node = sudoer(tmp_path)
    node.owners["/etc/spark-pulse/helper.toml"] = USER
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "owned by uid" in report.helper["reason"]
    # Checked before enabling: no socket was ever enabled.
    assert not any("enable --now" in e["command"] for e in node.commands)
    assert not any(u.enabled for n, u in node.units.items() if "helper" in n)
    # The services are stopped too, and the reason says what was left behind.
    assert any(
        "stop" in e["command"] and "spark-pulse-helper.service" in e["command"]
        for e in node.commands
    )
    assert "left in place, with the helper disabled" in report.helper["reason"]
    hint = next(c for c in report.concessions if c.capability == "helper").cost
    assert "force_helper" not in hint


async def test_a_replaceable_parent_directory_writes_nothing(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)  # a running helper
    toml = node.read("/etc/spark-pulse/helper.toml")
    helper_build.write_bytes(BINARY + b" v2")
    node.owners["/usr/local/lib"] = USER  # the agent user owns a parent
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "failed"
    assert "/usr/local/lib" in report.helper["reason"]
    assert "nothing was written" in report.helper["reason"]
    later = [e["command"] for e in node.commands[mark:]]
    writes = [
        c
        for c in later
        if ("helper" in c or "mktemp" in c)
        and not c.startswith(("stat", "cat", "readlink", "systemctl is-", "rm -f"))
    ]
    assert writes == [], writes
    assert node.read("/etc/spark-pulse/helper.toml") == toml
    assert node.units["spark-pulse-helper.socket"].active  # left running


async def test_a_failed_post_check_restores_the_previous_link_then_stops(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    before = node.path(bootstrap.HELPER_BINARY, USER).readlink().name
    helper_build.write_bytes(BINARY + b" v2")
    Path(f"{helper_build}.version").write_text("2.9.2\n")
    node.owners["/etc/spark-pulse/helper.toml"] = USER  # a file, not a parent
    unit = "/etc/systemd/system/spark-pulse-helper.socket"
    old_unit = node.read(unit)
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "failed"
    assert "previous files and link" in report.helper["reason"]
    # The old helper's own files are back, not just its link.
    assert node.read("/etc/spark-pulse/helper.version").decode().strip() == "2.9.1"
    assert node.read(unit) == old_unit
    assert node.path(bootstrap.HELPER_BINARY, USER).readlink().name == before
    later = [e["command"] for e in node.commands[mark:]]
    assert any("mv -T" in c for c in later)  # the link swap is atomic
    restore = next(i for i, c in enumerate(later) if "ln -sfn spark-pulse-helper-" in c)
    stop = next(i for i, c in enumerate(later) if "disable --now" in c)
    assert restore < stop


async def test_an_operator_owned_state_directory_is_repaired_and_passes(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.owners["/var/lib/spark-pulse"] = USER
    node.path("/var/lib/spark-pulse", USER).chmod(0o775)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed", report.helper
    assert "/var/lib/spark-pulse" not in node.owners
    assert node.path("/var/lib/spark-pulse", USER).stat().st_mode & 0o777 == 0o755


async def test_a_skipped_downgrade_check_is_a_concession(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.path("/etc/spark-pulse/helper.version", USER).unlink()
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert any(
        c.capability == "helper" and "no recorded version" in c.detail
        for c in report.concessions
    )


async def test_a_changed_agent_uid_restarts_the_units(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    """A new `agent_uid` changes helper.toml and the sockets' group, not the
    binary, so only a restart on config/unit change picks it up."""
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.users[USER].uid = 1234
    mark = len(node.commands)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed"
    assert (
        node.read("/etc/spark-pulse/helper.toml").decode()
        == "agent_uid = 1234\nallow_unsigned_updates = true\n"
    )
    assert_stopped_together_then_sockets_started(
        [e["command"] for e in node.commands[mark:]]
    )


async def test_a_staged_file_swapped_after_upload_is_refused(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    from spark_pulse.mock.bootstrap_node import SimulatedSession

    real = SimulatedSession.upload

    async def swapped(self, data, remote_path, *, mode=0o600):
        if remote_path.endswith("/spark-pulse-helper"):
            data = b"a binary the operator slipped in"
        await real(self, data, remote_path, mode=mode)

    monkeypatch.setattr(SimulatedSession, "upload", swapped)
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "failed"
    assert "not the file the control plane sent" in report.helper["reason"]
    assert not node.exists(bootstrap.HELPER_BINARY)
    assert not node.exists("/etc/systemd/system/spark-pulse-helper.socket")


async def test_files_are_installed_from_a_root_only_directory_that_is_removed(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    commands = [e["command"] for e in node.commands]
    assert any("mktemp -d /var/lib/spark-pulse-stage.XXXXXX" in c for c in commands)
    assert any("sha256sum /var/lib/spark-pulse-stage." in c for c in commands)
    # Nothing is installed from the login user's own staging directory.
    finals = [
        c
        for c in commands
        if " install -m 0644 -o root" in c or " install -m 0755 -o root" in c
    ]
    assert finals and all("/var/lib/spark-pulse-stage." in c for c in finals)
    lib = tmp_path / f"node-{node.host}" / "var" / "lib"
    assert not list(lib.glob("spark-pulse-stage.*"))


async def test_an_unexpected_exception_is_a_failed_helper_not_a_failed_onboarding(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    def boom(*_a, **_k):
        raise RuntimeError("the transport fell over")

    monkeypatch.setattr(helper_install, "_check_sums", boom)
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "fell over" in report.helper["reason"]


async def test_no_sudo_is_needed_when_there_is_no_helper_to_install(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from tests.agent_bootstrap_fixtures import sudo_elevations

    monkeypatch.setattr(bootstrap, "helper_binary", lambda _target: None)
    node = make_node(tmp_path)  # the Spark: needs no elevation at all
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "skipped"
    assert sudo_elevations(node) == [] and node.sudo_prompts == 0


async def test_an_agent_running_as_root_gets_no_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path, uid=0)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "skipped"
    assert "root" in report.helper["reason"]
    assert not node.exists("/etc/spark-pulse/helper.toml")


def test_the_downgrade_rule():
    assert helper_install.refuses_downgrade("spark-pulse-helper 2.10.0", "2.9.1")
    assert not helper_install.refuses_downgrade("spark-pulse-helper 2.9.0", "2.9.1")
    assert not helper_install.refuses_downgrade("spark-pulse-helper 2.9.1", "2.9.1")
    assert not helper_install.refuses_downgrade("garbled", "2.9.1")


def test_the_plan_names_every_file_and_no_secret():
    plan = helper_install.plan_install(
        BINARY, user="alex", group="alex", uid=1000, home="/home/alex", version="2.9.1"
    )
    assert plan.versioned_path == f"{bootstrap.HELPER_BINARY}-{plan.sha12}"
    commands = [s.command for s in plan.install_steps("/stage")]
    assert any("-o alex -g alex" in c and "0700" in c for c in commands)
    assert not any("enable" in c for c in commands), "enabling comes after the check"
    assert [s.command.split()[1] for s in plan.activate_steps()] == [
        "enable",
        "stop",
        "start",
    ]
    assert set(plan.units) == set(UNITS)
    assert set(plan.digests) == set(plan.staged)


# ── The second review (#250) ─────────────────────────────────────────────────


async def test_a_system_unit_agent_runs_as_root_so_it_gets_no_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    report = await install(
        agent_server, agent_fleet, node, agent_bundle, scope="system"
    )

    assert report.scope == "system"
    assert report.helper["status"] == "skipped"
    assert report.helper["reason"] == "the agent runs as root (system unit)"
    assert not node.exists("/etc/spark-pulse/helper.toml")


async def test_an_installed_but_unhealthy_helper_is_repaired_not_left_alone(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.units["spark-pulse-helper.socket"].enabled = False  # somebody disabled it
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed"
    assert node.units["spark-pulse-helper.socket"].enabled


async def test_a_missing_versioned_binary_is_repaired(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.path(bootstrap.HELPER_BINARY, USER).resolve().unlink()
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed"
    assert node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes() == BINARY


async def test_every_command_the_plan_uses_must_be_runnable_before_anything_is_written(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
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
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "skipped"
    assert "sha256sum" in report.helper["reason"]
    assert not node.exists("/etc/spark-pulse/helper.toml")


async def test_a_sudo_declined_midway_is_failed_and_names_what_was_written(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    from spark_pulse.agent.bootstrap_probe import PrivilegedRunner, SudoDeclined

    real = PrivilegedRunner.run

    async def run(self, command, *, why, timeout=60.0, stdin=None):
        if command.startswith("ln -sfn"):
            raise SudoDeclined(why, "the policy changed")
        return await real(self, command, why=why, timeout=timeout, stdin=stdin)

    monkeypatch.setattr(PrivilegedRunner, "run", run)
    node = sudoer(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.connected
    assert report.helper["status"] == "failed"
    assert "install the helper binary" in report.helper["reason"]


def plan_for(uid=1000):
    return helper_install.plan_install(
        BINARY, user="alex", group="alex", uid=uid, home="/home/alex", version="2.9.1"
    )


def good_stats(plan, **overrides):
    stats = {p: (0o755, 0, 0) for p in plan.checked_paths()}
    stats[helper_install.STAGE_DIR] = (0o700, plan.uid, plan.uid)
    stats.update(overrides)
    return stats


def test_a_group_writable_parent_is_unsafe_only_if_the_agent_is_in_the_group():
    plan = plan_for()
    parent = "/usr/local/lib"
    stats = good_stats(plan, **{parent: (0o775, 0, 50)})  # root:staff 0775
    assert helper_install.unsafe_paths(plan, stats, frozenset({1000})) == []
    unsafe = helper_install.unsafe_paths(plan, stats, frozenset({1000, 50}))
    assert unsafe and parent in unsafe[0]
    other = good_stats(plan, **{parent: (0o757, 0, 0)})
    assert helper_install.unsafe_paths(plan, other, frozenset())


def test_a_path_that_could_not_be_read_is_a_failure_naming_it():
    plan = plan_for()
    stats = good_stats(plan)
    stats[plan.versioned_path] = None
    problems = helper_install.unsafe_paths(plan, stats, frozenset())
    assert problems == [f"{plan.versioned_path} is missing or could not be inspected"]


def test_stat_output_is_keyed_by_path_not_by_position():
    text = "755 0 0 /b\n644 0 0 /a\n"  # /c failed and printed nothing
    parsed = helper_install._parse_stat(text)
    assert parsed == {"/b": (0o755, 0, 0), "/a": (0o644, 0, 0)}
    assert parsed.get("/c") is None


def test_versions_are_compared_padded():
    refuses = helper_install.refuses_downgrade
    assert not refuses("2.9", "2.9.0")
    assert not refuses("2.9.0", "2.9")
    assert refuses("2.9.1", "2.9")
    assert not refuses("2.9", "2.9.1")


def test_the_shipped_version_is_read_from_the_file_beside_the_build(tmp_path):
    binary = tmp_path / "helper"
    assert helper_install.shipped_version(binary) == ""  # no file: unknown
    Path(f"{binary}.version").write_text("7.1.2\n")
    assert helper_install.shipped_version(binary) == "7.1.2"
    Path(f"{binary}.version").write_text("garbage")
    assert helper_install.shipped_version(binary) == ""
    assert not helper_install.refuses_downgrade("9.9.9", "")
    assert not helper_install.refuses_downgrade("", "1.0")


# ── The third review (#250) ──────────────────────────────────────────────────


def test_every_distinct_command_shape_is_checked_up_front():
    shapes = [c for c in plan_for().root_commands()]
    assert any(c.startswith("install -d") for c in shapes)  # a directory install
    assert not any(c.startswith("mkdir") for c in shapes)  # the state dir is root's
    assert any(c.startswith("install -m") for c in shapes)  # a file install
    assert any(c.startswith(("mktemp", "sha256sum", "ln", "rm")) for c in shapes)
    assert len(shapes) == len(set(shapes))
    verbs = {c.split()[1] for c in shapes if c.startswith("systemctl")}
    assert {"daemon-reload", "enable", "stop", "start", "disable"} <= verbs


def test_after_check_enables_when_safe_and_deactivates_when_not():
    plan = plan_for()
    steps, unsafe = plan.after_check(good_stats(plan), frozenset())
    assert unsafe is None and steps[0].argv[:2] == ("systemctl", "enable")

    bad = good_stats(plan, **{"/usr/local/lib": (0o777, 0, 0)})
    steps, unsafe = plan.after_check(bad, frozenset())
    assert isinstance(unsafe, helper_install.HelperUnsafe)
    assert [s.argv[:2] for s in steps] == [
        ("systemctl", "disable"),
        ("systemctl", "stop"),
    ]


def test_stage_securely_never_writes_through_a_planted_symlink(tmp_path, monkeypatch):
    import tempfile

    victim = tmp_path / "victim"
    victim.write_text("precious")
    planted = tmp_path / "planted"
    planted.mkdir(mode=0o700)
    (planted / "spark-pulse-helper").symlink_to(victim)
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(planted))

    with pytest.raises(OSError):
        helper_install.stage_securely(plan_for())
    assert victim.read_text() == "precious"
    assert not planted.exists(), "a failed staging removes its directory"


def test_stage_securely_makes_a_fresh_private_directory_with_every_file():
    import os
    import shutil

    plan = plan_for()
    stage = helper_install.stage_securely(plan)
    try:
        assert os.stat(stage).st_mode & 0o777 == 0o700
        assert sorted(os.listdir(stage)) == sorted(plan.staged)
        assert all(
            os.stat(os.path.join(stage, n)).st_mode & 0o777 == 0o600
            for n in plan.staged
        )
    finally:
        shutil.rmtree(stage)


def test_the_apply_command_quotes_the_executable(monkeypatch):
    monkeypatch.setattr(
        helper_install.shutil, "which", lambda _n: "/opt/my env/bin/spark-pulse"
    )
    command = helper_install.apply_command("alex")
    assert "'/opt/my env/bin/spark-pulse' install-helper --apply" in command


def test_the_control_agents_user_comes_from_its_unit():
    from unittest.mock import Mock

    ran = Mock(return_value=Mock(returncode=0, stdout="spark\n"))
    assert helper_install.control_agent_user(ran) == "spark"
    assert ran.call_args.kwargs["timeout"] == helper_install.LOCAL_TIMEOUT


def test_the_directories_checked_before_writing():
    paths = plan_for().preflight_paths()
    assert "/etc/systemd/system" in paths and "/usr/local/lib" in paths
    assert "/usr/local/lib/spark-pulse" not in paths  # repaired by install -d
    assert "/var/lib/spark-pulse" not in paths
    assert helper_install.unsafe_before_writing(
        plan_for(), {"/usr/local": (0o777, 0, 0)}
    )
    assert not helper_install.unsafe_before_writing(plan_for(), {})  # all missing


def test_the_skipped_check_names_the_side_that_is_missing():
    plan = plan_for()
    facts = helper_install.Facts(link=PurePosixPath(plan.versioned_path).name)
    assert (
        "no recorded version on the node" in helper_install.assess(plan, facts).notes[0]
    )
    facts.recorded_version = "2.9.1"
    unknown = helper_install.plan_install(
        BINARY, user="alex", group="alex", uid=1000, home="/home/alex", version=""
    )
    assert "shipped version unknown" in helper_install.assess(unknown, facts).notes[0]


async def test_an_unreadable_group_is_skipped_not_guessed(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    real = SimulatedSession.run

    async def empty(self, command, *a, **k):
        done = await real(self, command, *a, **k)
        if command.startswith("id -gn"):
            return dataclasses.replace(done, stdout="")
        return done

    monkeypatch.setattr(SimulatedSession, "run", empty)
    report = await install(agent_server, agent_fleet, sudoer(tmp_path), agent_bundle)
    assert report.helper["status"] == "skipped"
    assert "could not read the agent's group" in report.helper["reason"]


async def test_the_helper_binary_is_read_once_off_the_event_loop(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build, monkeypatch
):
    import threading

    reads = []
    real = Path.read_bytes

    def spy(self):
        if self == helper_build:
            reads.append(threading.current_thread() is threading.main_thread())
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", spy)
    await install(agent_server, agent_fleet, sudoer(tmp_path), agent_bundle)
    assert reads == [False]


async def test_a_reinstall_keeps_an_explicit_false_for_unsigned_updates(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    """Root's switch (#356): every install writes it `true`, and one root set to
    `false` stays `false` through the next install."""
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    assert b"allow_unsigned_updates = true" in node.read("/etc/spark-pulse/helper.toml")
    path = node.path("/etc/spark-pulse/helper.toml", "root")
    path.write_text("agent_uid = 1000\nallow_unsigned_updates = false\n")
    helper_build.write_bytes(BINARY + b" v2")  # something to install
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "installed", report.helper
    assert (
        node.read("/etc/spark-pulse/helper.toml").decode()
        == "agent_uid = 1000\nallow_unsigned_updates = false\n"
    )


def test_the_switch_is_read_from_the_config_text():
    switch = helper_install.switch_of
    assert switch("agent_uid = 1\nallow_unsigned_updates = false\n") is False
    assert switch("agent_uid = 1\nallow_unsigned_updates = true # now\n") is True
    assert switch("agent_uid = 1\n") is None
    assert switch(None) is None
    assert switch("allow_unsigned_updates = maybe\n") is None


def test_only_an_explicit_false_changes_what_a_plan_writes():
    plan = helper_install.plan_install(
        b"bin", user="a", group="a", uid=1000, home="/h", version="1.0.0"
    )
    assert "allow_unsigned_updates = true" in plan.config
    for existing in (None, "agent_uid = 1000\n", plan.config):
        same = helper_install.with_existing_switch(
            plan, helper_install.Facts(config=existing)
        )
        assert same is plan
    kept = helper_install.with_existing_switch(
        plan,
        helper_install.Facts(
            config="agent_uid = 1000\nallow_unsigned_updates = false\n"
        ),
    )
    assert "allow_unsigned_updates = false" in kept.config
    assert kept.staged["helper.toml"] == kept.config.encode()
    import hashlib

    assert (
        kept.digests["helper.toml"] == hashlib.sha256(kept.config.encode()).hexdigest()
    )


def test_a_user_site_install_puts_the_package_on_roots_path(monkeypatch, tmp_path):
    """Root's python cannot see ``~/.local/lib/pythonX.Y/site-packages``: the
    printed line carries ``PYTHONPATH``, and with it a root interpreter imports
    the package from where it really is."""
    import subprocess
    import sys
    import sysconfig

    site = tmp_path / ".local" / "lib" / "python3.12" / "site-packages"
    (site / "spark_pulse").mkdir(parents=True)
    (site / "spark_pulse" / "__init__.py").write_text("MARK = 1\n")
    monkeypatch.setattr(
        helper_install, "__file__", str(site / "spark_pulse" / "agent" / "x.py")
    )
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)  # not a virtualenv
    monkeypatch.setattr(helper_install.shutil, "which", lambda _n: None)
    monkeypatch.setattr(sysconfig, "get_path", lambda _k: "/usr/lib/python3/site")
    command = helper_install.apply_command("alex")
    assert f"sudo env PYTHONPATH={site} " in command
    # Root's view: only the env var leads to the package.
    env_part = command.split("sudo ", 1)[1].split(" ")
    assert env_part[:2] == ["env", f"PYTHONPATH={site}"]
    out = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "import spark_pulse; print(spark_pulse.MARK)",
            str(site),
        ],
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "1"


def test_a_venv_or_system_install_needs_no_pythonpath(monkeypatch):
    import sys
    import sysconfig
    from pathlib import Path

    # A virtualenv runs its own interpreter.
    monkeypatch.setattr(sys, "base_prefix", sys.prefix + "-base")
    assert helper_install.root_python_path() == ""
    # A system install: the package sits in the interpreter's own purelib.
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    here = Path(helper_install.__file__).resolve().parents[2]
    monkeypatch.setattr(sysconfig, "get_path", lambda _k: str(here))
    assert helper_install.root_python_path() == ""
    assert "PYTHONPATH" not in helper_install.apply_command("alex")


def test_an_unparseable_switch_is_refused_never_rewritten_to_true():
    plan = helper_install.plan_install(
        b"bin", user="a", group="a", uid=1000, home="/h", version="1.0.0"
    )
    with pytest.raises(
        helper_install.HelperSwitchInvalid, match="neither true nor false"
    ):
        helper_install.with_existing_switch(
            plan,
            helper_install.Facts(
                config="agent_uid = 1\nallow_unsigned_updates = nope\n"
            ),
        )


def test_an_install_that_writes_true_says_updates_are_unsigned():
    assert "unsigned until release signing lands" in helper_install.UNSIGNED_NOTICE
    assert "allow_unsigned_updates = false" in helper_install.UNSIGNED_NOTICE


def test_the_binary_is_installed_before_the_config_that_names_a_new_key():
    plan = helper_install.plan_install(
        b"bin", user="a", group="a", uid=1000, home="/h", version="1.0.0"
    )
    whys = [step.why for step in plan.install_steps("/stage")]
    assert whys.index("install the helper binary") < whys.index("write helper.toml")


async def test_an_unparseable_switch_on_a_peer_is_a_structured_refusal(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    node.path("/etc/spark-pulse/helper.toml", "root").write_text(
        "agent_uid = 1000\nallow_unsigned_updates = nope\n"
    )
    helper_build.write_bytes(BINARY + b" v2")
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper.get("refused") == "invalid_switch", report.helper
    assert "neither true nor false" in report.helper["reason"]
    assert b"nope" in node.read("/etc/spark-pulse/helper.toml")  # untouched


def test_a_reinstall_stops_sockets_and_services_together_then_starts_the_sockets():
    plan = plan_for()
    commands = [s.argv for s in plan.activate_steps()]
    assert [c[:2] for c in commands] == [
        ("systemctl", "enable"),
        ("systemctl", "stop"),
        ("systemctl", "start"),
    ]
    assert set(commands[1][2:]) == set(plan.sockets) | set(plan.services)
    assert set(commands[2][2:]) == set(plan.sockets)


@pytest.mark.parametrize("printed", ["2.6.0.dev3", "2.6.0-rc.1", "2.6.0rc1", "2.6.0"])
def test_build_helper_keeps_the_whole_version_token(tmp_path, printed):
    import subprocess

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
    assert helper_install.shipped_version(binary) == printed


def test_dev_and_pre_release_versions_order_as_pep_440():
    refuses = helper_install.refuses_downgrade
    assert refuses("2.6.0.dev3", "2.6.0.dev2")
    assert not refuses("2.6.0.dev2", "2.6.0.dev3")
    assert not refuses("2.6.0.dev9", "2.6.0a1")
    assert refuses("2.6.0rc1", "2.6.0b9")
    assert refuses("2.6.0", "2.6.0rc9")
    assert not refuses("2.6.0rc1", "2.6.0")
    assert not refuses("2.6.0-rc.1", "2.6.0rc1")  # the same release, two spellings
    assert not refuses("2.6.0rc1", "2.6.0-rc.1")
    assert refuses("spark-pulse-helper 2.6.0-rc.2", "2.6.0rc1")


def test_the_agent_installer_stops_sockets_and_services_together_then_starts_the_sockets():
    # The helper step the join runs moved from install.sh into the agent (#359);
    # #361 replaces it with the agent's own helper installer.
    script = (Path(__file__).parent.parent / "agent/src/install.rs").read_text()
    assert "try-restart" not in script
    stop = script.index('vec!["systemctl", "stop"]')
    start = script.index('vec!["systemctl", "start"]')
    assert stop < start
    assert "stop.extend(sockets" in script and "stop.extend(services" in script


@pytest.mark.parametrize(
    "text",
    ["2.6.0.devx", "2.6.0-banana", "garbled", "2.6.0.dev3x", ""],
)
def test_unrecognised_text_after_the_numbers_is_not_a_version(text):
    assert helper_install.parse_version(text) is None
    assert not helper_install.refuses_downgrade(
        text, "1.0.0"
    )  # reported, never a release


def test_an_unparsable_recorded_version_is_reported_by_the_decision():
    facts = helper_install.Facts(link="x", recorded_version="2.6.0.devx")
    decision = helper_install.assess(plan_for(), facts, force=False)
    assert any("is not a version" in n for n in decision.notes)


def test_trailing_text_after_a_whole_version_is_ignored():
    assert helper_install.parse_version("2.6.0 junk") == helper_install.parse_version(
        "2.6.0"
    )
    assert helper_install.parse_version("spark-pulse-helper 2.6.0.dev3 (build 1)")


def test_build_helper_is_valid_shell():
    import subprocess

    script = Path(__file__).parent.parent / "scripts" / "build-helper.sh"
    subprocess.run(["bash", "-n", str(script)], check=True)
