"""The SSH bootstrap installer, against nodes that do not exist.

Everything here is real except the machine. The control plane is a real
:class:`ControlPlaneServer` on ephemeral loopback ports with a real CA; the
the bundle is really built and really unpacked; the enrolment is a real gRPC call
over real TLS; and the agent that appears in the hub is a real
a simulated node holding a real mTLS stream. What is simulated is the machine —
its filesystem, its logins, its sudo policy, its Docker socket and its systemd
— because that is the thing there is a matrix of, and the matrix is where the
installer is either right or wrong.

The properties, in the order they cost the most to get wrong:

* a password and a private key appear in no log record and in no command line,
  ever, on any path (:func:`test_no_secret_reaches_a_log_record_or_a_command`);
* the least-privilege install is chosen, and a node that needs no elevation
  gets **zero** sudo calls;
* an existing identity converges or is refused loudly, never ignored;
* a token works once;
* what could not be obtained is reported, not swallowed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil

import pytest

from spark_pulse.agent import agent_render, bootstrap
from spark_pulse.agent.bootstrap import (
    ExistingIdentity,
    NodeAccess,
    install_agent,
    remove_node_and_identity,
    uninstall_agent_keep_identity,
)
from spark_pulse.agent.bootstrap_probe import NodeCapabilities, probe_node
from spark_pulse.agent.bootstrap_transport import (
    AuthFailed,
    BootstrapError,
    HostKeyDeclined,
    RootPasswordBootstrap,
    generate_keypair,
)
from spark_pulse.agent.bootstrap_transport import RunResult
from spark_pulse.mock.bootstrap_node import (
    InProcessAgentRunner,
    SimulatedNode,
    SimulatedUser,
    SudoPolicy,
)
from tests.agent_bootstrap_fixtures import (
    HOST,
    PASSWORD,
    SUDO_PASSWORD,
    USER,
    confirm,
    decline,
    do_install,
    make_mac,
    make_node,
    password_prompt,
    sudo_elevations,
)

pytestmark = pytest.mark.asyncio


# ── The happy path, end to end ──────────────────────────────────────────────


async def test_install_enrol_connect_on_a_node_that_needs_no_root(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The measured Spark: docker group, linger on. Zero sudo, and connected."""
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)

    assert report.scope == "user"
    assert report.connected is True
    assert report.node_id
    assert agent_server.hub.is_connected(report.node_id)
    assert agent_server.ledger.get(report.node_id) is not None

    # The whole point of preferring a user unit.
    assert sudo_elevations(node) == []
    assert node.sudo_prompts == 0
    assert report.privileged_calls == []
    assert report.concessions == []

    # It really is installed: a unit, a symlinked bundle, an identity.
    assert node.exists(
        f"/home/{USER}/.config/systemd/user/spark-pulse-agent.service", USER
    )
    assert node.exists(f"/home/{USER}/.local/share/spark-pulse/agent/current", USER)
    assert node.exists(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    unit = node.read(
        f"/home/{USER}/.config/systemd/user/spark-pulse-agent.service", USER
    ).decode()
    assert "RestartPreventExitStatus=2" in unit
    assert "SPARK_PULSE_AGENT_DIR=" in unit


async def test_the_token_file_is_gone_and_the_token_is_dead(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """§3.1 step 8: invalidated on the control plane, overwritten on the host."""
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)

    staging = f"/home/{USER}/.cache/spark-pulse/bootstrap"
    assert not node.exists(f"{staging}/token", USER)

    # Every token this control plane ever minted is spent.
    grants = (
        agent_server.ledger._state.tokens.values()
    )  # noqa: SLF001 - the ledger's own state
    assert grants and all(grant.used_at for grant in grants)


async def test_a_replayed_token_is_refused(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """One node, one token, one use. A second enrolment with it is rejected."""
    from spark_pulse.mock.agent_node import enroll_at

    token = agent_server.mint_token("worker-1")
    identity = await enroll_at(
        agent_server.enrollment_target(),
        token,
        trust_bundle_pem=agent_server.trust_bundle_pem,
        trust_bundle_pin=agent_server.trust_bundle_pin,
        directory=tmp_path / "first",
        name="worker-1",
    )
    assert identity.node_id

    with pytest.raises(Exception) as caught:
        await enroll_at(
            agent_server.enrollment_target(),
            token,
            trust_bundle_pem=agent_server.trust_bundle_pem,
            trust_bundle_pin=agent_server.trust_bundle_pin,
            directory=tmp_path / "second",
            name="worker-1",
        )
    assert "already used" in str(caught.value)


# ── The operator's part ─────────────────────────────────────────────────────


async def test_a_declined_host_key_sends_nothing(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    agent_fleet.add(node)
    with pytest.raises(HostKeyDeclined):
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            confirm_host_key=decline,
            password_prompt=password_prompt(PASSWORD),
        )
    # Not one command ran, so not one byte of the password could have moved.
    assert node.commands == []
    assert node.uploads == []


async def test_the_fingerprint_is_offered_before_the_password_is_asked_for(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Order matters: §3.1 requires confirmation *before* the password is sent."""
    order: list[str] = []

    async def confirming(host_key):
        order.append(f"fingerprint:{host_key.fingerprint}")
        return True

    async def asking(_question):
        order.append("password")
        return PASSWORD

    node = make_node(tmp_path)
    await do_install(
        agent_server,
        agent_fleet,
        node,
        agent_bundle,
        confirm_host_key=confirming,
        password_prompt=asking,
    )
    assert order[0].startswith("fingerprint:SHA256:")
    assert order[1] == "password"


async def test_a_wrong_password_fails_before_anything_is_installed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    agent_fleet.add(node)
    with pytest.raises(AuthFailed):
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            confirm_host_key=confirm,
            password_prompt=password_prompt("not-the-password"),
        )
    assert node.commands == []
    assert not node.exists(f"/home/{USER}/.local/share/spark-pulse/agent", USER)


async def test_root_with_a_password_is_named_not_guessed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Ubuntu 24.04's PermitRootLogin=prohibit-password, detected up front."""
    node = SimulatedNode(
        HOST,
        tmp_path / "rootnode",
        users={"root": SimulatedUser(name="root", uid=0, password="hunter2")},
    )
    agent_fleet.add(node)
    with pytest.raises(RootPasswordBootstrap) as caught:
        await install_agent(
            agent_server,
            host=HOST,
            username="root",
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            confirm_host_key=confirm,
            password_prompt=password_prompt("hunter2"),
        )
    assert "prohibit-password" in str(caught.value)
    # Named before the password was even asked for, let alone sent.
    assert node.commands == []


async def test_only_the_public_half_of_the_key_ever_reaches_the_node(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)

    keypair = bootstrap.control_plane_keypair(agent_server)
    private = keypair.private_openssh.decode()
    authorized = node.read(f"/home/{USER}/.ssh/authorized_keys", USER).decode()
    assert keypair.public_openssh.split()[1] in authorized
    for entry in node.commands:
        assert private not in (entry["command"] or "")
        assert private not in (entry["stdin"] or "")
    for upload in node.uploads:
        assert upload["size"] < len(private) or "authorized" not in upload["path"]


async def test_an_operator_supplied_key_asks_for_no_password_at_all(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    pair = generate_keypair("operator")
    node = make_node(tmp_path, password=None)
    node.users[USER].authorized_keys.add(pair.public_openssh)
    agent_fleet.add(node)

    async def never(_question):  # pragma: no cover - must not be called
        raise AssertionError("a password was asked for despite a key being supplied")

    report = await install_agent(
        agent_server,
        host=node.host,
        username=USER,
        control_host="127.0.0.1",
        connector=agent_fleet,
        bundle=agent_bundle,
        private_key=pair.private_openssh,
        confirm_host_key=confirm,
        password_prompt=never,
    )
    assert report.connected
    assert report.used_password is False
    assert report.key_generated is False


# ── The capability matrix ───────────────────────────────────────────────────


async def test_linger_off_is_enabled_with_one_privileged_call(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, linger=False)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)

    assert report.scope == "user"
    assert report.connected
    assert node.linger[USER] is True
    assert [call["why"] for call in report.privileged_calls] == [
        f"enable lingering for {USER}"
    ]
    assert node.sudo_prompts == 1
    assert report.concessions == []


async def test_a_reinstall_restarts_the_agent_onto_the_new_bundle(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """`enable --now` is a no-op on a running unit, so a reinstall must restart
    it explicitly or the freshly unpacked binary never takes effect — the
    fault that left a node on the old agent after an upgrade."""
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    mark = len(node.commands)
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    later = [e["command"] for e in node.commands[mark:]]
    assert any(
        "restart spark-pulse-agent.service" in c for c in later
    ), "the reinstall must restart the unit"
    assert not any(
        "enable --now spark-pulse-agent.service" in c for c in later
    ), "enable --now would not replace a running agent"


async def test_offer_sudoers_installs_the_nmcli_grant_for_fabric_config(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The browser onboarding opts in, so the agent gets passwordless nmcli and
    the fabric can be configured over it afterwards."""
    node = make_node(tmp_path)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    assert any("spark-pulse-agent-nmcli" in step for step in report.steps)
    for kind in ("nmcli", "memory", "tuning"):
        written = node.read(f"/etc/sudoers.d/spark-pulse-agent-{kind}").decode()
        # The text is the shipped agent's (held to fixtures in the agent's own
        # tests); a machine with no agent binary to ask gets a marked stand-in.
        assert written == (
            agent_render.sudoers(kind, USER)
            or f"# simulated {kind} drop-in\n{USER} ALL=(root) NOPASSWD: /usr/bin/true\n"
        )
        assert not node.exists(f"/etc/sudoers.d/.spark-pulse-agent-{kind}.new")
    assert not any(c.capability == "fabric-sudoers" for c in report.concessions)


@pytest.mark.parametrize(
    ("node_sudo", "kind"),
    [
        ("sudo-rs 0.2.13", "sudo-rs"),
        ("Sudo version 1.9.9", "older than 1.9.10"),
        ("", "could not tell"),
    ],
)
async def test_a_node_whose_sudo_cannot_take_the_nmcli_rule_gets_the_others(
    agent_server, agent_fleet, agent_bundle, tmp_path, node_sudo, kind
):
    """The rule is rendered for the node's own sudo, whatever the control plane
    runs: the node says its version, and loses only the nmcli drop-in."""
    node = make_node(tmp_path)
    node.sudo_version = node_sudo
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    for other in ("memory", "tuning"):
        assert node.exists(f"/etc/sudoers.d/spark-pulse-agent-{other}")
    said = [c for c in report.concessions if c.capability == "sudoers-unsupported"]
    assert len(said) == 1 and kind in said[0].detail


async def test_a_node_that_can_take_the_rule_gets_it(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    node.sudo_version = "Sudo version 1.9.15p5"
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert not [c for c in report.concessions if c.capability == "sudoers-unsupported"]


@pytest.mark.parametrize(
    ("control_sudo", "node_sudo", "node_takes"),
    [
        ("sudo-rs 0.2.13", "Sudo version 1.9.15p5", True),
        ("Sudo version 1.9.15p5", "sudo-rs 0.2.13", False),
    ],
)
def test_a_render_for_a_node_follows_the_nodes_sudo_not_the_control_planes(
    tmp_path, monkeypatch, control_sudo, node_sudo, node_takes
):
    """The real agent binary, with a fake ``sudo`` first in PATH for the machine
    the control plane runs on: a render that names the node's sudo ignores it,
    and one that names none (a drop-in that stays here) follows it."""
    from spark_pulse.agent import bundle

    try:
        bundle.host_binary()
    except bundle.MissingAgentBinary:
        pytest.skip("needs a built agent (cd agent && cargo build)")
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "sudo").write_text(f"#!/bin/sh\necho '{control_sudo}'\n")
    (fake / "sudo").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")

    def render(*extra):
        return agent_render._render(
            ["sudoers", "nmcli", "--user", USER, *extra], "the nmcli drop-in"
        )

    if node_takes:
        assert "nmcli ^connection" in render("--sudo-version", node_sudo)
        with pytest.raises(agent_render.NotWritable):
            render()
    else:
        with pytest.raises(agent_render.NotWritable):
            render("--sudo-version", node_sudo)
        assert "nmcli ^connection" in render()
    # An unreadable version on the node writes no nmcli rule, and says so.
    with pytest.raises(agent_render.NotWritable, match="could not tell"):
        render("--sudo-version", "")


async def test_without_offer_sudoers_no_nmcli_grant_is_written(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert report.connected
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-memory")


async def test_the_privileged_summary_names_the_manager_restart(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The pre-consent summary lists every elevated command, the group's
    manager restart included, so an operator auditing sudo use is not
    surprised by a call that was never named."""
    from spark_pulse.agent.bootstrap import _privileged_needs, paths_for
    from spark_pulse.agent.bootstrap_probe import probe_node

    node = make_node(tmp_path, docker_socket=False, linger=False)
    agent_fleet.add(node)
    caps = await probe_node(
        await agent_fleet.connect(node.host, USER, password=PASSWORD), username=USER
    )
    whys = [why for why, _ in _privileged_needs(caps, paths_for("user", caps))]
    assert f"add {USER} to the docker group" in whys
    assert f"apply the docker group to {USER}'s service manager" in whys


async def test_linger_off_and_no_sudo_password_is_a_named_concession(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Declining is allowed. What it costs is said out loud.

    Entered with a key rather than a password, because a login password we
    already hold is reused for sudo rather than asking the operator twice for
    the same secret — so declining is only reachable on a key-authenticated
    node.
    """
    pair = generate_keypair("operator")
    node = make_node(tmp_path, host="10.0.0.8", password=None, linger=False)
    node.users[USER].authorized_keys.add(pair.public_openssh)
    agent_fleet.add(node)
    report = await install_agent(
        agent_server,
        host=node.host,
        username=USER,
        control_host="127.0.0.1",
        connector=agent_fleet,
        bundle=agent_bundle,
        private_key=pair.private_openssh,
        confirm_host_key=confirm,
        sudo_password_prompt=password_prompt(None),
    )
    assert report.connected
    assert node.linger.get(USER) is not True
    concessions = {c.capability for c in report.concessions}
    assert "linger" in concessions
    linger = next(c for c in report.concessions if c.capability == "linger")
    assert "logs out" in linger.cost
    assert node.sudo_prompts == 0


async def test_passwordless_sudo_is_used_without_asking_for_anything(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, linger=False, sudo=SudoPolicy(mode="nopasswd"))

    async def never(_question):  # pragma: no cover
        raise AssertionError("a sudo password was asked for on a NOPASSWD node")

    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, sudo_password_prompt=never
    )
    assert report.connected
    assert node.linger[USER] is True
    assert node.sudo_prompts == 0
    assert [call["via"] for call in report.privileged_calls] == ["sudo -n"]


async def test_a_scoped_nopasswd_list_is_not_mistaken_for_working_sudo(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The configuration that fails halfway through if it is misread.

    ``sudo -n -l`` exits 0 here, and the only thing it is free for is a
    ``systemctl`` this install does not need. Reading that as "sudo works"
    would send ``loginctl enable-linger`` through ``sudo -n``, get a password
    prompt nobody answers, and stop with the node already changed.
    """
    node = make_node(
        tmp_path,
        linger=False,
        sudo=SudoPolicy(
            mode="scoped",
            commands=("/usr/bin/systemctl restart spark-pulse-agent.service",),
            password=SUDO_PASSWORD,
        ),
    )
    agent_fleet.add(node)
    caps = await probe_node(
        await agent_fleet.connect(node.host, USER, password=PASSWORD), username=USER
    )
    assert caps.sudo.permitted is True
    assert caps.sudo.passwordless_all is False
    assert caps.sudo.password_required is True
    assert caps.sudo.free_for("loginctl enable-linger alex") is False
    assert (
        caps.sudo.free_for("/usr/bin/systemctl restart spark-pulse-agent.service")
        is True
    )

    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert report.connected
    assert node.linger[USER] is True
    # It fell through to the password, which is the only thing that works here.
    assert [call["via"] for call in report.privileged_calls] == ["sudo -S"]


async def test_a_wrong_sudo_password_is_named(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    from spark_pulse.agent.bootstrap_probe import SudoAuthFailed

    pair = generate_keypair("operator")
    node = make_node(tmp_path, password=None, linger=False)
    node.users[USER].authorized_keys.add(pair.public_openssh)
    agent_fleet.add(node)
    with pytest.raises(SudoAuthFailed):
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            private_key=pair.private_openssh,
            confirm_host_key=confirm,
            sudo_password_prompt=password_prompt("wrong"),
        )


async def test_sudo_is_authenticated_on_every_call_not_once(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """tty_tickets: each exec channel is its own session, so each call pays.

    Three privileged actions are needed here — lingering, adding the docker
    group, and restarting the user manager so the group takes effect — and
    each must authenticate. An installer that assumed one authentication
    covered the install would show one prompt and fail on the next action.
    """
    node = make_node(tmp_path, linger=False, docker_socket=False)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert node.sudo_prompts == 3
    assert [call["via"] for call in report.privileged_calls] == [
        "sudo -S",
        "sudo -S",
        "sudo -S",
    ]


async def test_a_sudo_password_that_differs_from_the_login_password_is_asked_for(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Sudo does not have to use the login password — LDAP or SSSD routinely
    does not — so a refusal is a question, not a failure."""
    asked: list[str] = []

    async def prompt(question: str) -> str:
        asked.append(question)
        return SUDO_PASSWORD

    node = make_node(tmp_path, linger=False, sudo_password=SUDO_PASSWORD)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, sudo_password_prompt=prompt
    )
    assert report.connected
    assert node.linger[USER] is True
    # Asked once, after the login password was refused — not twice, and not
    # before there was any reason to.
    assert len(asked) == 1
    assert "refused" in asked[0]


async def test_requiretty_is_detected_rather_than_waited_on(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, linger=False)
    node.requiretty = True
    agent_fleet.add(node)
    session = await agent_fleet.connect(node.host, USER, password=PASSWORD)
    caps = await probe_node(session, username=USER)
    assert caps.sudo.requiretty is True
    assert "tty" in caps.sudo.detail

    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    # Still installs — a user unit needs no sudo — and says what it lost.
    assert report.connected
    assert any(c.capability == "linger" for c in report.concessions)


async def test_no_docker_socket_is_fixed_by_adding_the_group_and_restarting(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The group is added *and applied*: the user manager is restarted so the
    agent starts able to run containers, with no concession left for a human."""
    node = make_node(tmp_path, docker_socket=False, groups=("adm", "sudo"))
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert report.connected
    assert "docker" in node.users[USER].groups
    assert node.user_manager_restarts == 1
    assert not any(c.capability == "docker" for c in report.concessions)
    assert any("docker group" in step for step in report.steps)
    assert any("run containers straight away" in step for step in report.steps)


async def test_docker_group_cannot_be_applied_without_a_uid_is_a_concession(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """A machine account with no numeric uid cannot have its manager restarted
    by id; the group is added but the operator is told it needs a re-login."""
    node = make_node(tmp_path, docker_socket=False, groups=("adm", "sudo"), uid=-1)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert node.user_manager_restarts == 0
    docker = next(c for c in report.concessions if c.capability == "docker")
    assert "docker group" in docker.detail
    assert "next login" in docker.cost


async def test_a_docker_daemon_that_is_down_is_not_read_as_no_permission(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, docker_running=False)
    agent_fleet.add(node)
    caps = await probe_node(
        await agent_fleet.connect(node.host, USER, password=PASSWORD), username=USER
    )
    assert caps.docker_socket is False
    assert "Cannot connect to the Docker daemon" in caps.docker_error
    # The group is intact; this is a daemon problem, not a credentials one.
    assert caps.in_docker_group is True


async def test_no_user_manager_is_refused_with_the_reason_not_given_a_system_unit(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The agent's installer writes the login user's own unit and nothing else,
    so a node with no ``systemd --user`` manager is refused by name."""
    node = make_node(tmp_path, user_manager=False, sudo=SudoPolicy(mode="nopasswd"))
    with pytest.raises(BootstrapError) as caught:
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert "no systemd --user manager" in str(caught.value)
    assert "nothing was installed" in str(caught.value)
    assert not node.exists("/etc/systemd/system/spark-pulse-agent.service")


async def test_an_explicitly_requested_scope_is_never_quietly_downgraded(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, user_manager=False, sudo=SudoPolicy(mode="nopasswd"))
    agent_fleet.add(node)
    with pytest.raises(BootstrapError) as caught:
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            scope="user",
            confirm_host_key=confirm,
            password_prompt=password_prompt(PASSWORD),
        )
    assert "no systemd --user manager" in str(caught.value)
    assert "nothing was installed" in str(caught.value)


async def test_a_system_unit_is_not_a_scope_any_more(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    with pytest.raises(BootstrapError) as caught:
        await do_install(agent_server, agent_fleet, node, agent_bundle, scope="system")
    assert "only as the login user's own unit" in str(caught.value)
    assert _installer_commands(node, "install") == []


async def test_a_root_login_is_refused_not_given_a_system_unit(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    pair = generate_keypair("operator")
    node = SimulatedNode(
        HOST,
        tmp_path / "rootnode",
        users={
            "root": SimulatedUser(
                name="root",
                uid=0,
                authorized_keys={pair.public_openssh},
                groups=("root",),
            )
        },
        docker_socket_users={"root"},
    )
    agent_fleet.add(node)
    with pytest.raises(BootstrapError) as caught:
        await install_agent(
            agent_server,
            host=HOST,
            username="root",
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            private_key=pair.private_openssh,
            confirm_host_key=confirm,
        )
    assert "login user is root" in str(caught.value)
    assert sudo_elevations(node) == []


# ── Identity: converge, or refuse loudly ────────────────────────────────────


async def test_reinstalling_converges_on_the_identity_the_node_has(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    first = await do_install(agent_server, agent_fleet, node, agent_bundle)
    identity = node.read(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )

    second = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert second.converged is True
    assert second.node_id == first.node_id
    assert second.connected
    assert (
        node.read(
            f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
        )
        == identity
    )


async def test_an_identity_this_control_plane_does_not_know_is_refused_loudly(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """A node from another cluster. Not ignored, the way k0s ignores its token."""
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)

    # The control plane's memory of it is gone — a rebuilt ledger, or a node
    # that belonged to somebody else's cluster.
    identity_path = node.path(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    import json

    data = json.loads(identity_path.read_text())
    data["node_id"] = "00000000-0000-4000-8000-000000000000"
    identity_path.write_text(json.dumps(data))

    with pytest.raises(ExistingIdentity) as caught:
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    message = str(caught.value)
    assert "00000000-0000-4000-8000-000000000000" in message
    assert "remove_node_and_identity" in message


# ── Installed, but never dialled home ───────────────────────────────────────


async def test_an_agent_that_never_dials_home_is_reported_not_claimed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, agent_dials_home=False)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, connect_timeout=1.0
    )
    assert report.node_id  # it enrolled: the token was spent
    assert report.connected is False
    dial = next(c for c in report.concessions if c.capability == "dial-home")
    assert "has not appeared in the hub" in dial.detail
    assert "systemctl" in dial.cost


# ── Uninstall and remove are two different things ───────────────────────────


async def test_uninstall_keeps_the_identity_and_reinstall_rejoins_as_the_same_node(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    first = await do_install(agent_server, agent_fleet, node, agent_bundle)
    access = NodeAccess(host=node.host, username=USER)

    removed = await uninstall_agent_keep_identity(
        agent_server, access, connector=agent_fleet, bundle=agent_bundle
    )
    assert removed.node_id == first.node_id
    assert not node.exists(f"/home/{USER}/.local/share/spark-pulse/agent/current", USER)
    assert not node.exists(
        f"/home/{USER}/.config/systemd/user/spark-pulse-agent.service", USER
    )
    # The identity is exactly what "keep identity" means.
    assert node.exists(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    assert agent_server.ledger.get(first.node_id) is not None

    again = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert again.node_id == first.node_id
    assert again.converged is True


async def test_remove_wipes_the_identity_and_the_next_install_is_a_new_node(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    first = await do_install(agent_server, agent_fleet, node, agent_bundle)
    access = NodeAccess(host=node.host, username=USER)

    await remove_node_and_identity(
        agent_server, access, connector=agent_fleet, bundle=agent_bundle
    )
    assert not node.exists(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    assert agent_server.ledger.get(first.node_id) is None

    again = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert again.node_id != first.node_id
    assert again.converged is False


# ── Secrets ─────────────────────────────────────────────────────────────────


async def test_no_secret_reaches_a_log_record_or_a_command(
    agent_server, agent_fleet, agent_bundle, tmp_path, caplog
):
    """The assertion this whole design exists to make possible.

    Neither the node password nor the sudo password nor the control plane's
    private key appears in any log record emitted anywhere in the process, in
    any command line sent to the node, or in the enrolment token file left on
    disk. The password may appear in exactly one place: the stdin of a
    ``sudo -S``, which is where §3.1 says to put it.
    """
    node = make_node(
        tmp_path, linger=False, docker_socket=False, sudo_password=SUDO_PASSWORD
    )
    with caplog.at_level(logging.DEBUG):
        report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert report.connected

    private = bootstrap.control_plane_keypair(agent_server).private_openssh.decode()
    secrets = [PASSWORD, SUDO_PASSWORD, private]

    for record in caplog.records:
        rendered = record.getMessage() + repr(record.args)
        for secret in secrets:
            assert secret not in rendered, f"{secret!r} leaked into {record.name}"

    for entry in node.commands:
        for secret in secrets:
            assert secret not in entry["command"], f"{secret!r} reached a command line"

    # And it did travel — on stdin, exactly once per privileged call.
    stdins = [entry["stdin"] for entry in node.commands if entry["stdin"]]
    assert any(SUDO_PASSWORD in (value or "") for value in stdins)
    assert all(private not in (value or "") for value in stdins)

    # Nothing secret is left on the node's disk either.
    for path in node.root.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for secret in secrets:
            assert secret not in text, f"{secret!r} was written to {path}"


async def test_the_report_carries_the_probe_results(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """A node none of us has seen has to be explainable from the report alone."""
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    caps = report.capabilities
    assert caps["user"] == USER
    assert caps["docker_socket"] is True
    assert caps["linger"] is True
    assert caps["user_manager"] is True
    assert "sudo" in caps and "detail" in caps["sudo"]
    assert report.scope_reason
    assert report.bundle["version"]
    assert any("probed" in step for step in report.steps)


# ── The confirmed host key, written where OpenSSH will look ─────────────────
#
# The confirmation happened inside AsyncSSH and ended there, so rsync — which
# runs under OpenSSH with ``StrictHostKeyChecking=yes`` — refused every
# bootstrapped node with *No ED25519 host key is known*. The workaround on a
# real cluster was ``ssh-keyscan``, which trusts whatever answers; these tests
# are that the key which was actually confirmed is the one recorded.


async def test_a_successful_install_records_the_host_key_it_confirmed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    from spark_pulse.tools.ssh import trusted_entries

    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)

    entries = trusted_entries(node.host)
    assert entries, "the node's confirmed host key was not recorded"
    # The fingerprint the operator saw is the fingerprint of what was written.
    import base64
    import hashlib

    blob = base64.b64decode(entries[0].split(" ", 1)[1])
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    assert report.host_key_fingerprint == f"SHA256:{digest}"


async def test_a_declined_host_key_is_never_recorded(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Nothing was sent, so nothing is trusted — not even provisionally."""
    from spark_pulse.tools.ssh import known_hosts_path

    node = make_node(tmp_path)
    agent_fleet.add(node)
    with pytest.raises(HostKeyDeclined):
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            confirm_host_key=decline,
            password_prompt=password_prompt(PASSWORD),
        )
    assert not known_hosts_path().exists()


async def test_an_install_that_fails_records_nothing_either(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The key is recorded on the way out, not on the way in."""
    from spark_pulse.tools.ssh import known_hosts_path

    node = make_node(tmp_path)
    agent_fleet.add(node)
    with pytest.raises(BootstrapError):
        await install_agent(
            agent_server,
            host=node.host,
            username=USER,
            control_host="127.0.0.1",
            connector=agent_fleet,
            bundle=agent_bundle,
            confirm_host_key=confirm,
            password_prompt=password_prompt("not-the-password"),
        )
    assert not known_hosts_path().exists()


# ── The node's architecture picks its agent (#170) ──────────────────────────


@pytest.mark.parametrize(
    ("machine", "target"),
    [
        ("aarch64", "aarch64-unknown-linux-musl"),
        ("x86_64", "x86_64-unknown-linux-musl"),
    ],
)
async def test_the_installer_ships_the_binary_for_the_nodes_own_architecture(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch, machine, target
):
    """``uname -m`` on the node decides the target, not the control plane."""
    built: list[str] = []

    def spy(*, target, cache_dir=None, binary=None):
        built.append(target)
        return agent_bundle

    monkeypatch.setattr(bootstrap, "build_bundle", spy)
    node = make_node(tmp_path, machine=machine)
    report = await do_install(agent_server, agent_fleet, node, None)

    assert built == [target]
    assert report.capabilities["machine"] == machine
    assert report.connected is True


async def test_an_architecture_nothing_is_built_for_is_refused_before_shipping(
    agent_server, agent_fleet, tmp_path, monkeypatch
):
    from spark_pulse.agent.bundle import MissingAgentBinary

    monkeypatch.setattr(
        bootstrap, "build_bundle", lambda **_: pytest.fail("nothing to build")
    )
    node = make_node(tmp_path, machine="riscv64")
    with pytest.raises(MissingAgentBinary, match="riscv64"):
        await do_install(agent_server, agent_fleet, node, None)
    assert _installer_commands(node, "install") == []


async def test_the_probe_records_the_nodes_architecture(agent_fleet, tmp_path):
    node = make_node(tmp_path, machine="x86_64")
    agent_fleet.add(node)
    session = await agent_fleet.connect(node.host, USER, password=PASSWORD)
    caps = await probe_node(session, username=USER)
    assert caps.machine == "x86_64"
    assert caps.to_dict()["machine"] == "x86_64"
    assert caps.system == "Linux"


async def test_a_macs_agent_installs_as_a_launchd_job_and_never_asks_for_root(
    agent_server, agent_fleet, tmp_path, agent_bundle
):
    async def never(_question):
        pytest.fail("a Mac's agent needs no sudo password")

    node = make_mac(tmp_path)
    report = await do_install(
        agent_server,
        agent_fleet,
        node,
        agent_bundle,
        sudo_password_prompt=never,
        offer_sudoers=True,
    )
    assert report.connected and report.node_id
    assert report.unit_path.endswith("Library/LaunchAgents/com.sparkpulse.agent.plist")
    assert "/Library/Application Support/spark-pulse/" in report.identity_dir
    assert node.exists(report.unit_path, USER)
    assert sudo_elevations(node) == []
    commands = [entry["command"] for entry in node.commands]
    assert any(c.startswith("shasum -a 256 ") for c in commands)
    assert not any("systemctl --user restart" in c for c in commands)
    (installer,) = _installer_commands(node, "install")
    assert "--sudoers" not in installer
    assert not report.helper


async def test_a_mac_is_uninstalled_by_taking_its_job_out(
    agent_server, agent_fleet, tmp_path, agent_bundle
):
    node = make_mac(tmp_path)
    installed = await do_install(agent_server, agent_fleet, node, agent_bundle)
    access = bootstrap.NodeAccess(host=node.host, username=USER, host_key=node.host_key)
    report = await bootstrap.uninstall_agent_keep_identity(
        agent_server, access, connector=agent_fleet, bundle=agent_bundle
    )
    assert report.node_id == installed.node_id
    assert not node.exists(installed.unit_path, USER)
    assert node.exists(installed.identity_dir, USER)
    assert not node.units["com.sparkpulse.agent"].active


# ── The agent's own installer: the JSON contract ────────────────────────────


def _installer_commands(node: SimulatedNode, verb: str) -> list[dict]:
    return [
        c
        for c in node.commands
        if re.search(rf"/spark-pulse-agent-[0-9a-f]+ {verb} --json", c["command"])
    ]


def _staged_files(node: SimulatedNode) -> list[str]:
    directory = node.path(f"/home/{USER}/.cache/spark-pulse/bootstrap", USER)
    return sorted(p.name for p in directory.glob("*")) if directory.exists() else []


class _Scripted(InProcessAgentRunner):
    """A node whose installer answers as told, to hold the control plane to
    the report it reads rather than to what it hopes happened."""

    def __init__(self, result: RunResult, verb: str = "install"):
        super().__init__()
        self.result = result
        self.verb = verb

    async def __call__(self, node, user, argv, **kwargs):
        if argv[:1] == [self.verb]:
            return self.result
        return await super().__call__(node, user, argv, **kwargs)


async def test_the_installer_is_started_with_no_secret_in_its_argv(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(
        tmp_path, linger=False, docker_socket=False, sudo_password=SUDO_PASSWORD
    )
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    (started,) = _installer_commands(node, "install")
    argv = started["command"]
    assert "--scope user" in argv and "--sudoers nmcli,memory,tuning" in argv
    # The token is a file, the password is stdin, and neither is an argument.
    assert "--token-file" in argv and "--sudo-password-stdin" in argv
    assert "--token " not in argv
    assert SUDO_PASSWORD not in argv and PASSWORD not in argv
    assert started["stdin"] == f"{SUDO_PASSWORD}\n"
    assert _staged_files(node) == [], "the token is shredded, the installer removed"
    assert SUDO_PASSWORD not in json.dumps(report.to_dict())


async def test_the_privileged_steps_the_agent_took_are_in_the_report(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    via_agent = [c for c in report.privileged_calls if c["via"] == "agent sudo"]
    assert any("mv -T" in c["command"] for c in via_agent)
    assert all(PASSWORD not in c["command"] for c in via_agent)
    assert any("agent-nmcli" in step for step in report.steps)
    unit = node.read(
        f"/home/{USER}/.config/systemd/user/spark-pulse-agent.service", USER
    ).decode()
    expected = agent_render.unit(
        USER, f"/home/{USER}", f"127.0.0.1:{agent_server.session_port}", "worker-1"
    )
    if expected is not None:
        assert unit == expected


async def test_a_node_whose_sudo_will_not_serve_still_gets_its_agent_and_says_what_it_lacks(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="none"))
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert any(c.capability == "sudoers" for c in report.concessions)


async def test_an_installer_that_prints_no_report_is_a_named_failure_and_the_token_is_gone(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, runner=_Scripted(RunResult(1, "", "boom")))
    with pytest.raises(BootstrapError, match="printed no report: boom"):
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert not node.exists(f"/home/{USER}/.cache/spark-pulse/bootstrap/token", USER)


async def test_a_failed_install_still_removes_the_uploaded_installer(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, runner=_Scripted(RunResult(1, "", "boom")))
    with pytest.raises(BootstrapError):
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert _staged_files(node) == []


async def test_an_identity_the_agent_refuses_to_replace_is_the_existing_identity_error(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    refused = RunResult(
        2,
        json.dumps({"ok": False, "error": "enrolled to another control plane"}),
        "",
    )
    node = make_node(tmp_path, runner=_Scripted(refused))
    with pytest.raises(ExistingIdentity, match="another control plane") as raised:
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert (
        raised.value.directory
        == f"/home/{USER}/.local/share/spark-pulse/agent-identity"
    )
    assert _staged_files(node) == []


async def test_a_report_that_says_not_ok_carries_the_agents_reason(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    refused = RunResult(1, json.dumps({"ok": False, "error": "no bus"}), "")
    node = make_node(tmp_path, runner=_Scripted(refused))
    with pytest.raises(BootstrapError, match="failed on 10.0.0.7: no bus"):
        await do_install(agent_server, agent_fleet, node, agent_bundle)


async def test_a_binary_that_arrives_changed_is_never_run(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.mock.bootstrap_node import SimulatedSession

    async def lying(self, parts, stdin, as_root):
        return RunResult(0, f"{'0' * 64}  {parts[-1]}\n", "")

    monkeypatch.setattr(SimulatedSession, "_cmd_sha256sum", lying)
    node = make_node(tmp_path)
    with pytest.raises(BootstrapError, match="does not match the one that was sent"):
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert _installer_commands(node, "install") == []


async def test_uninstall_has_the_agent_remove_the_drop_ins_and_the_staging(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True)
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-tuning")

    report = await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        bundle=agent_bundle,
    )
    assert any("removed" in step for step in report.steps)
    for kind in ("nmcli", "memory", "tuning"):
        assert not node.exists(f"/etc/sudoers.d/spark-pulse-agent-{kind}")
    assert _staged_files(node) == []
    first, second = _installer_commands(node, "uninstall")
    assert "--remove-identity" not in first["command"]
    assert "--privileged-only" not in first["command"]
    assert "--privileged-only" in second["command"]
    assert "--sudo-password-stdin" in second["command"]
    assert PASSWORD not in second["command"]
    assert second["stdin"] == f"{PASSWORD}\n"
    assert not any(c.capability == "sudoers" for c in report.concessions)


async def test_a_node_that_needs_no_password_is_never_asked_for_one(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    await do_install(agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True)

    async def forbidden(_text: str) -> str:
        raise AssertionError("asked for a password nothing needed")

    await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        sudo_password_prompt=forbidden,
        bundle=agent_bundle,
    )
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert len(_installer_commands(node, "uninstall")) == 1


@pytest.mark.parametrize("typed", ["", "not-the-password"])
async def test_an_empty_or_wrong_password_leaves_the_drop_ins_and_never_aborts(
    agent_server, agent_fleet, agent_bundle, tmp_path, typed
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True)
    report = await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(typed),
        bundle=agent_bundle,
    )
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert any(c.capability == "sudoers" for c in report.concessions)
    assert not node.exists(
        f"/home/{USER}/.local/share/spark-pulse/agent", USER
    ), "the unprivileged part still happened"


async def test_uninstall_without_a_prompt_leaves_the_drop_ins_and_the_agent_says_so(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True)
    report = await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert any(
        "left in place" in c.detail and c.capability == "sudoers"
        for c in report.concessions
    )


async def test_a_system_unit_from_an_older_control_plane_is_stopped_and_removed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))
    unit = node.path("/etc/systemd/system/spark-pulse-agent.service", "root")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")
    root = node.path("/opt/spark-pulse/agent", "root")
    root.mkdir(parents=True, exist_ok=True)

    report = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert not unit.exists() and not root.exists()
    assert report.scope == "system"
    assert any(
        "systemctl disable --now spark-pulse-agent.service" in c["command"]
        for c in node.commands
    )


async def test_a_root_login_can_remove_a_system_unit(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))
    unit = node.path("/etc/systemd/system/spark-pulse-agent.service", "root")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")
    node.users[USER].uid = 0  # the same login, now root

    report = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert not unit.exists()
    assert any("removed /etc/systemd/system" in step for step in report.steps)


async def test_a_system_unit_that_was_left_is_a_concession_not_a_removal(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)  # sudo wants a password and none is offered
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))
    unit = node.path("/etc/systemd/system/spark-pulse-agent.service", "root")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")

    report = await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert unit.exists()
    assert not any(step.startswith("removed") for step in report.steps)
    assert any("left in place" in c.detail for c in report.concessions)


async def test_a_refused_teardown_still_forgets_the_node_when_removing(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    node.agent_runner = _Scripted(RunResult(1, "", "boom"), verb="uninstall")
    assert agent_server.ledger.get(report.node_id) is not None

    removed = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert agent_server.ledger.get(report.node_id) is None
    assert any(c.capability == "install" for c in removed.concessions)
    with pytest.raises(BootstrapError, match="printed no report"):
        await uninstall_agent_keep_identity(
            agent_server,
            NodeAccess(host=node.host, username=USER),
            connector=agent_fleet,
            bundle=agent_bundle,
        )


async def test_an_install_beside_a_system_unit_is_refused_before_anything_is_written(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    unit = node.path("/etc/systemd/system/spark-pulse-agent.service", "root")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")
    with pytest.raises(BootstrapError, match="two agents"):
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert _installer_commands(node, "install") == []
    assert not node.exists(
        f"/home/{USER}/.config/systemd/user/spark-pulse-agent.service", USER
    )


async def test_a_drop_in_that_will_not_install_costs_that_drop_in_not_the_agent(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.mock.bootstrap_node import SimulatedSession

    async def refuses(self, parts, stdin, as_root):
        return RunResult(1, "", "visudo: parse error")

    monkeypatch.setattr(SimulatedSession, "_cmd_visudo", refuses)
    node = make_node(tmp_path)
    report = await do_install(
        agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True
    )
    assert report.connected
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert any(c.capability == "sudoers" for c in report.concessions)


async def test_the_token_and_the_window_end_when_the_agent_has_enrolled_not_after_the_install(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    seen: list[tuple[bool, int]] = []

    class Lingering(InProcessAgentRunner):
        async def __call__(self, node, user, argv, **kwargs):
            result = await super().__call__(node, user, argv, **kwargs)
            if argv[:1] == ["install"]:
                # The unit is "still starting": the install is not over.
                await asyncio.sleep(3.5)
                seen.append(
                    (agent_server._window_users > 0, agent_server.ledger.live_tokens())
                )
            return result

    node = make_node(tmp_path, runner=Lingering())
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    assert report.connected, "enrolment completed before the window closed"
    assert seen == [(False, 0)]


async def test_a_half_removed_node_has_its_identity_wiped_and_the_ledger_told(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    # The unit and the release are gone; the identity is what is left.
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))
    assert node.exists(paths.identity_dir, USER)
    assert agent_server.ledger.get(report.node_id) is not None

    wiped = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert not node.exists(paths.identity_dir, USER)
    assert agent_server.ledger.get(report.node_id) is None
    assert any("wiped" in step for step in wiped.steps)


async def test_nothing_left_means_nothing_wiped_and_the_ledger_is_not_touched(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))

    # The agent finds the identity gone by the time it looks: it says it
    # removed none, so nobody is forgotten and nothing is reported wiped.
    real = bootstrap._agent_report

    def nothing_removed(*args, **kwargs):
        outcome = real(*args, **kwargs)
        return {**outcome, "removed_identity": False}

    monkeypatch.setattr(bootstrap, "_agent_report", nothing_removed)
    wiped = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert agent_server.ledger.get(report.node_id) is not None
    assert not any(step.startswith("wiped") for step in wiped.steps)
    assert any("no identity was removed" in step for step in wiped.steps)


async def test_a_system_install_removed_with_its_identity_is_forgotten_by_the_ledger(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    # What an older control plane left: a root unit and a root-owned identity.
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))
    shutil.rmtree(node.path(paths.identity_dir, USER))
    unit = node.path("/etc/systemd/system/spark-pulse-agent.service", "root")
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Unit]\n")
    identity = node.path("/var/lib/spark-pulse/agent/identity.json", "root")
    identity.parent.mkdir(parents=True, exist_ok=True)
    identity.write_text(json.dumps({"node_id": report.node_id}))
    assert agent_server.ledger.get(report.node_id) is not None

    wiped = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert not identity.exists() and not unit.exists()
    assert wiped.node_id == report.node_id
    assert agent_server.ledger.get(report.node_id) is None


async def test_drop_ins_the_agent_never_recorded_are_not_worth_a_password(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)  # no drop-ins

    async def forbidden(_text: str) -> str:
        raise AssertionError("asked for a password for nothing recorded")

    report = await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        sudo_password_prompt=forbidden,
        bundle=agent_bundle,
    )
    assert not any(c.capability == "sudoers" for c in report.concessions)
    assert len(_installer_commands(node, "uninstall")) == 1


async def test_what_a_failed_run_did_is_recorded_before_it_is_raised():
    report = bootstrap.InstallReport(host="h", username="u")
    failed = RunResult(
        1,
        json.dumps(
            {
                "ok": False,
                "error": "could not move into place",
                "steps": [
                    {"action": "write", "target": "/home/u/x"},
                    {
                        "action": "run",
                        "target": "sudo -n mv -T /etc/sudoers.d/.a /etc/sudoers.d/a",
                        "status": 1,
                    },
                ],
                "warnings": [{"capability": "linger", "message": "no linger"}],
            }
        ),
        "",
    )
    with pytest.raises(BootstrapError, match="could not move"):
        bootstrap._agent_report(failed, report, "the agent's installer")
    assert any("write /home/u/x" in step for step in report.steps)
    assert not any("installed" in step for step in report.steps)
    (call,) = report.privileged_calls
    assert call["returncode"] == 1
    assert [c.capability for c in report.concessions] == ["linger"]


async def test_a_failure_to_open_the_window_still_revokes_the_token(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    minted: list[str] = []
    real = agent_server.mint_token

    def spy(*args, **kwargs):
        minted.append(real(*args, **kwargs))
        return minted[-1]

    async def broken():
        raise RuntimeError("the listener would not open")

    monkeypatch.setattr(agent_server, "mint_token", spy)
    monkeypatch.setattr(agent_server, "window_enter", broken)
    node = make_node(tmp_path)
    with pytest.raises(RuntimeError, match="would not open"):
        await do_install(agent_server, agent_fleet, node, agent_bundle)
    (token,) = minted
    grant = agent_server.ledger.token_for(token)
    assert grant is None or grant.used_at > 0  # revoked
    assert agent_server.ledger.live_tokens() == 0
    assert _staged_files(node) == []


async def test_a_missing_agent_binary_still_forgets_the_node_when_removing(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    node.machine = "riscv64"  # nothing is built for it: no uninstaller to run
    removed = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
    )
    assert agent_server.ledger.get(report.node_id) is None
    assert any(c.capability == "install" for c in removed.concessions)


async def test_a_refused_sudo_password_is_one_concession_and_no_sudoers_in_argv(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo_password=SUDO_PASSWORD)
    report = await do_install(
        agent_server,
        agent_fleet,
        node,
        agent_bundle,
        offer_sudoers=True,
        sudo_password_prompt=password_prompt("wrong"),
    )
    assert report.connected
    assert [c.capability for c in report.concessions].count("sudoers") == 1
    (started,) = _installer_commands(node, "install")
    assert "--sudoers" not in started["command"]
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")


async def test_uninstall_removes_only_the_drop_ins_the_agent_recorded(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path, sudo=SudoPolicy(mode="nopasswd"))
    await do_install(agent_server, agent_fleet, node, agent_bundle, offer_sudoers=True)
    # A drop-in somebody else wrote under a name this agent also uses, but that
    # it never recorded, is not its to remove once the record says otherwise.
    state = node.path(f"/home/{USER}/.local/share/spark-pulse/sudoers-dropins", USER)
    state.write_text("nmcli\n")
    await uninstall_agent_keep_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert not node.exists("/etc/sudoers.d/spark-pulse-agent-nmcli")
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-memory")
    assert node.exists("/etc/sudoers.d/spark-pulse-agent-tuning")


async def test_a_partial_identity_still_forgets_the_node_when_the_agent_names_none(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await do_install(agent_server, agent_fleet, node, agent_bundle)
    paths = bootstrap.paths_for(
        "user", NodeCapabilities(user=USER, uid=1000, home=f"/home/{USER}")
    )
    node.path(paths.unit_path, USER).unlink()
    shutil.rmtree(node.path(paths.install_root, USER))

    # The agent reports a wipe but names no node: the id the control plane read
    # from the identity before the teardown is the one forgotten.
    real = bootstrap._agent_report

    def unnamed(*args, **kwargs):
        outcome = real(*args, **kwargs)
        return {**outcome, "node_id": None}

    monkeypatch.setattr(bootstrap, "_agent_report", unnamed)
    await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    assert agent_server.ledger.get(report.node_id) is None


async def test_a_wipe_that_could_not_use_sudo_says_the_identity_was_left_for_want_of_it(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    await do_install(agent_server, agent_fleet, node, agent_bundle)
    real = bootstrap._agent_report

    def pending(*args, **kwargs):
        outcome = real(*args, **kwargs)
        return {**outcome, "removed_identity": False, "sudo_pending": True}

    monkeypatch.setattr(bootstrap, "_agent_report", pending)
    wiped = await remove_node_and_identity(
        agent_server,
        NodeAccess(host=node.host, username=USER),
        connector=agent_fleet,
        bundle=agent_bundle,
    )
    said = [step for step in wiped.steps if "no identity was removed" in step]
    assert said and "sudo was not available" in said[0], wiped.steps
    assert "found none to wipe" not in said[0]


async def test_an_installer_warning_about_a_dropin_is_filed_under_what_that_dropin_costs():
    report = bootstrap.InstallReport(host="n1", username=USER)
    bootstrap._record_agent_warnings(
        report,
        {
            "warnings": [
                {
                    "capability": "sudoers",
                    "message": "refused; carrying on without that sudoers drop-in",
                    "dropin": "nmcli",
                },
                {"capability": "linger", "message": "no lingering"},
            ]
        },
    )
    fabric, linger = report.concessions
    assert fabric.cost == bootstrap.SUDOERS_DROPINS[0].lost
    assert "the fabric cannot be configured" in fabric.cost
    assert "see the concession" not in fabric.cost + linger.cost
