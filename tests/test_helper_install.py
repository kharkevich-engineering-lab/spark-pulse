"""Installing the privileged helper as root units (#250), over a simulated node.

The node's filesystem is real and its systemd is simulated, so what is asserted
is what landed where, who may write it, and what a second run does. The helper
binary is a few bytes: nothing here executes it.
"""

from __future__ import annotations

import pytest

from spark_pulse.agent import bootstrap, helper_install
from spark_pulse.mock.bootstrap_node import SudoPolicy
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
)


@pytest.fixture
def helper_build(tmp_path, monkeypatch):
    path = tmp_path / "spark-pulse-helper-built"
    path.write_bytes(BINARY)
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
    assert node.read("/etc/spark-pulse/helper.toml").decode() == "agent_uid = 1000\n"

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
    assert any("try-restart" in e["command"] for e in node.commands[mark:])


async def test_a_newer_installed_helper_is_not_downgraded(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    await install(agent_server, agent_fleet, node, agent_bundle)
    helper_build.write_bytes(b"older build")
    node.helper_version = "999.0.0"
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "skipped"
    assert "newer" in report.helper["reason"]
    assert node.path(bootstrap.HELPER_BINARY, USER).resolve().read_bytes() == BINARY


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


async def test_a_replaceable_parent_directory_fails_the_check(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_build
):
    node = sudoer(tmp_path)
    node.owners["/usr/local/lib"] = USER  # the agent user owns a parent
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    assert report.helper["status"] == "failed"
    assert "/usr/local/lib" in report.helper["reason"]
    assert not any("enable --now" in e["command"] for e in node.commands)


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
    assert node.read("/etc/spark-pulse/helper.toml").decode() == "agent_uid = 1234\n"
    restarts = [
        e["command"] for e in node.commands[mark:] if "try-restart" in e["command"]
    ]
    assert restarts and all(
        "spark-pulse-helper.service" in c and "spark-pulse-actions.socket" in c
        for c in restarts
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
        "try-restart",
    ]
    assert set(plan.units) == set(UNITS)
    assert set(plan.digests) == set(plan.staged)
