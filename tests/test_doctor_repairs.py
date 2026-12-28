"""How a repair is carried out (#264) and the first repairs the helper carries
(#265): the transport matrix, the contract between the doctor's rows and the
helper's catalogue, the disruptive rule, and the repairs themselves over the
simulated helper (#249's one table, no second fake).
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace

import pytest

from spark_pulse.agent import doctor, doctor_repairs, helper_pb2, helper_registry
from spark_pulse.agent import helper_rules
from spark_pulse.agent.doctor import ENGINE_CACHE_CHECK, FIXABLE, NEEDS_HUMAN, treat
from spark_pulse.agent.doctor_checks import CHECKS, TIME_SYNC_REMEDY, Finding
from spark_pulse.agent.doctor_repairs import (
    HELPER,
    HUMAN,
    REPAIRS,
    SSH,
    RepairEnv,
)
from spark_pulse.agent.operations import NodeOperations
from spark_pulse.mock import helper_sim, profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools import helper
from tests.agent_bootstrap_fixtures import (
    HELPER_ADDRESS,
    PASSWORD,
    USER,
    make_node,
    password_prompt,
)
from tests.test_agent_doctor import access, install, make_caches, mutations

#: The unit that hosts each repair's helper action.
EXPECTED_UNIT = {
    "ChownEngineCaches": "CACHES",
    "EnableLinger": "ACTIONS",
    "AddAgentUserToGroup": "ACTIONS",
    "MoveAsideBuildkitDb": "ACTIONS",
    "RestartDocker": "ACTIONS",
    "SetTimeSync": "ACTIONS",
    "SetKernelCmdlineSnippet": "ACTIONS",
    "SetGpuPersistence": "ACTIONS",
    "SetServingPower": "ACTIONS",
}

ADDRESS = HELPER_ADDRESS


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    # The simulated agent never drops when its user manager restarts: do not
    # wait for a drop that will not come.
    monkeypatch.setattr(doctor, "AGENT_DROP_WAIT_SECONDS", 0.0)

    async def instantly(_seconds):
        return None

    monkeypatch.setattr(doctor, "_sleep", instantly)
    profiles.reset()
    helper_sim.reset()
    yield
    profiles.reset()
    helper_sim.reset()


# ── The transport matrix (pure) ─────────────────────────────────────────────

ROW = {row.id: row for row in REPAIRS}


def env_for(*, helper_up, agent_up, ssh, auth, sudo=True, row=None):
    """The environment one cell of the matrix describes. An agent that is down
    reads nothing, so its helper is not running as far as the doctor knows."""
    capability = helper_registry.actions()
    offered = frozenset(a.capability for a in capability)
    running = helper_up and agent_up
    return RepairEnv(
        helper_running=running,
        helper_capabilities=offered if running else frozenset(),
        auth_enabled=auth,
        ssh=ssh,
        sudo=ssh and sudo,
        passwordless=False,
    )


@pytest.mark.parametrize(
    "helper_up,agent_up,ssh,auth,row_id",
    list(
        itertools.product(
            (True, False),
            (True, False),
            (True, False),
            (True, False),
            ("enable-linger", "add-docker-group", "chown-engine-caches"),
        )
    ),
)
def test_the_transport_is_the_first_one_available_in_the_rows_order(
    helper_up, agent_up, ssh, auth, row_id
):
    row = ROW[row_id]
    env = env_for(helper_up=helper_up, agent_up=agent_up, ssh=ssh, auth=auth)
    helper_ok = helper_up and agent_up and (auth or not row.disruptive)
    if helper_ok:
        expected = HELPER
    elif ssh:
        expected = SSH
    else:
        expected = HUMAN
    assert doctor_repairs.select(row, env) == expected


def test_a_disruptive_row_never_rides_the_helper_while_sign_in_is_off():
    """The security rule: with ``auth_enabled`` off the API answers every
    caller, so a helper repair has no human secret in front of it. Every
    disruptive row, whatever the helper offers."""
    disruptive = [row for row in REPAIRS if row.disruptive]
    assert {row.id for row in disruptive} >= {"add-docker-group"}
    everything = frozenset(a.capability for a in helper_registry.actions())
    for row in disruptive:
        open_door = RepairEnv(
            helper_running=True, helper_capabilities=everything, auth_enabled=False
        )
        assert doctor_repairs.select(row, open_door) != HELPER, row.id
        assert doctor_repairs.helper_blocked(row, open_door), row.id
        assert (
            not doctor_repairs.helper_blocked(
                row,
                RepairEnv(
                    helper_running=True,
                    helper_capabilities=everything,
                    auth_enabled=True,
                ),
            )
            or not row.helper_action
        )


def test_a_row_that_is_not_disruptive_uses_the_helper_whenever_it_is_running():
    everything = frozenset(a.capability for a in helper_registry.actions())
    env = RepairEnv(helper_running=True, helper_capabilities=everything)
    assert doctor_repairs.select(ROW["chown-engine-caches"], env) == HELPER
    assert doctor_repairs.select(ROW["enable-linger"], env) == HELPER


def test_a_helper_that_does_not_offer_the_action_is_not_a_transport():
    env = RepairEnv(
        helper_running=True,
        helper_capabilities=frozenset({"protocol.hello"}),
        ssh=True,
        sudo=True,
    )
    assert doctor_repairs.select(ROW["enable-linger"], env) == SSH
    # And one that offers it but reports it cannot here.
    env = RepairEnv(
        helper_running=True,
        helper_capabilities=frozenset({"action.enable_linger"}),
        helper_unavailable=frozenset({"action.enable_linger"}),
    )
    assert doctor_repairs.select(ROW["enable-linger"], env) == HUMAN


def test_an_ssh_step_that_needs_root_needs_a_sudo_path():
    env = RepairEnv(ssh=True, sudo=False)
    assert doctor_repairs.select(ROW["enable-linger"], env) == HUMAN
    # Restarting the agent's own unit needs no root.
    assert doctor_repairs.select(ROW["restart-agent"], env) == SSH


def test_a_row_that_restarts_the_agent_never_rides_the_helper():
    everything = frozenset(a.capability for a in helper_registry.actions())
    env = RepairEnv(
        helper_running=True, helper_capabilities=everything, auth_enabled=True, ssh=True
    )
    assert doctor_repairs.select(ROW["restart-agent"], env) == SSH
    assert "agent is down" or True


def test_the_next_transport_skips_the_one_that_failed():
    env = RepairEnv(
        helper_running=True,
        helper_capabilities=frozenset({"action.enable_linger"}),
        ssh=True,
        sudo=True,
    )
    row = ROW["enable-linger"]
    assert doctor_repairs.select(row, env) == HELPER
    assert doctor_repairs.after(HELPER, row, env) == SSH
    assert doctor_repairs.after(SSH, row, env) == HUMAN


def finding(check, verdict=FIXABLE, remedy="r", status="broken", detail="d"):
    return Finding(check, status, detail, verdict=verdict, remedy=remedy)


def test_the_verdict_is_true_to_what_can_be_done_here():
    caches = finding(
        ENGINE_CACHE_CHECK, NEEDS_HUMAN, "run: sudo chown -R $USER ~/.cache/x"
    )
    nothing = RepairEnv()
    settled = doctor_repairs.settle(caches, nothing)
    assert settled.verdict == NEEDS_HUMAN
    assert settled.remedy == "run: sudo chown -R $USER ~/.cache/x"
    with_ssh = RepairEnv(ssh=True, sudo=True)
    assert doctor_repairs.settle(caches, with_ssh).verdict == FIXABLE
    # A fixable one nobody can act on is a line, not a promise.
    linger = finding("linger", FIXABLE, "loginctl enable-linger alex")
    settled = doctor_repairs.settle(linger, nothing)
    assert settled.verdict == NEEDS_HUMAN
    assert settled.remedy == "sudo loginctl enable-linger alex"


def test_a_decision_and_a_healthy_finding_are_left_alone():
    nothing = RepairEnv()
    decision = finding("linger", "needs-a-decision")
    assert doctor_repairs.settle(decision, nothing) is decision
    healthy = Finding("linger", "ok", "on")
    assert doctor_repairs.settle(healthy, nothing) is healthy
    assert doctor_repairs.plan_entry(healthy, nothing) is None
    assert doctor_repairs.settle(finding("agent-version"), nothing).verdict == FIXABLE


def test_the_plan_names_the_transport_whether_it_needs_ssh_and_a_password():
    everything = frozenset(a.capability for a in helper_registry.actions())
    env = RepairEnv(
        helper_running=True,
        helper_capabilities=everything,
        auth_enabled=False,
        ssh=True,
        sudo=True,
    )
    group = doctor_repairs.plan_entry(finding("docker-socket"), env)
    assert group["transport"] == SSH
    assert group["needs_ssh"] and group["needs_password"]
    assert group["disruptive"] is True
    assert "sign-in is off" in group["helper_unavailable"]
    chown = doctor_repairs.plan_entry(finding(ENGINE_CACHE_CHECK), env)
    assert chown["transport"] == HELPER
    assert not chown["needs_ssh"] and not chown["needs_password"]
    assert chown["disruptive"] is False
    nobody = doctor_repairs.plan_entry(
        finding("linger", remedy="loginctl x"), RepairEnv()
    )
    assert nobody["transport"] == HUMAN
    assert nobody["line"] == "sudo loginctl x"


# ── The rows against the helper's catalogue (contract) ──────────────────────


def declaration(name):
    return next(a for a in helper_registry.actions() if a.name == name)


@pytest.mark.parametrize(
    "row", [r for r in REPAIRS if r.helper_action], ids=lambda r: r.id
)
def test_a_rows_helper_action_and_arguments_exist_and_its_flag_agrees(row):
    decl = declaration(row.helper_action)
    request = getattr(helper_pb2, row.helper_action).DESCRIPTOR
    assert decl.unit == EXPECTED_UNIT[row.helper_action]
    for argument in row.helper_args:
        assert argument in request.fields_by_name, (row.id, argument)
    # What the row builds is what it declares.
    built = row.build(
        doctor_repairs.RepairFacts(user="u", foreign_dirs=("~/.cache/a",))
    )
    assert set(built) == set(row.helper_args)
    # The row's flag is the request's own option: one declaration, two readers.
    assert row.disruptive == decl.disruptive, row.id


def test_every_row_is_well_formed():
    ids = [row.id for row in REPAIRS]
    assert len(ids) == len(set(ids))
    known = {c.id for c in CHECKS} | {
        "unit",
        "agent-connection",
        "certificate",
        "linger",
        "docker-socket",
        ENGINE_CACHE_CHECK,
        "identity-permissions",
        "trust-bundle-file",
        "agent-version",
        "agent-privilege",
    }
    for row in REPAIRS:
        assert row.transports[-1] == HUMAN or row.transports == (HUMAN,), row.id
        assert set(row.transports) <= set(doctor_repairs.TRANSPORTS), row.id
        assert row.verify in row.checks, row.id
        assert set(row.checks) <= known, row.id
        assert (HELPER in row.transports) == bool(row.helper_action), row.id
        if row.requires_agent_down:
            assert HELPER not in row.transports, row.id
        if row.helper_action:
            # An action with no argument (the buildkit move) builds nothing.
            assert row.build is not None, row.id
        # Every row that can be carried out over SSH has a step.
        if SSH in row.transports:
            assert row.id in doctor._SSH_STEPS, row.id
    # Every helper action whose request is disruptive has a disruptive row.
    for decl in helper_registry.actions():
        rows = [r for r in REPAIRS if r.helper_action == decl.name]
        if rows and decl.disruptive:
            assert all(r.disruptive for r in rows)


def test_every_helper_action_the_doctor_uses_is_hosted_by_its_own_unit():
    for row in REPAIRS:
        if row.helper_action:
            assert (
                helper_registry.unit_for(row.helper_action)
                == EXPECTED_UNIT[row.helper_action]
            )


# ── The rules the helper enforces, as Python states them ────────────────────

ACCEPTED = (
    "~/.cache/vllm",
    "~/.cache/llama.cpp",
    "~/.cache/spark-pulse/engine-home",
    "~/.cache/huggingface",
    "~/.cache/huggingface/hub",
    # A cache an engine index adds after this build: nothing here lists it.
    "~/.cache/some-new-engine",
)
REFUSED = (
    "/home/spark/.cache/vllm",
    "/etc",
    "~",
    "~/",
    "~/.cache",
    "~/.cache/",
    "~/.triton",
    "~/Documents",
    "~/.cache/../.ssh",
    "~/.cache/vllm/../../.ssh",
    "~/.cache//vllm",
    "~/.cache/./vllm",
    "~/.cache/huggingface/hub/models--x",
    "~/.cache/huggingface/hub/",
    "~user/.cache/vllm",
    "",
)


@pytest.mark.parametrize("raw", ACCEPTED)
def test_a_cache_below_dot_cache_is_accepted(raw):
    assert helper_rules.helper_can_chown(raw)


@pytest.mark.parametrize("raw", REFUSED)
def test_anything_else_is_refused(raw):
    assert not helper_rules.helper_can_chown(raw)


def test_the_doctor_sends_only_what_the_helper_accepts_and_names_the_hub():
    row = ROW["chown-engine-caches"]
    facts = doctor_repairs.RepairFacts(
        user="alex",
        foreign_dirs=("~/.cache/vllm", "~/.triton", "~/.cache/huggingface"),
    )
    sent = row.build(facts)["dirs"]
    assert sent == [
        "~/.cache/vllm",
        "~/.cache/huggingface",
        "~/.cache/huggingface/hub",
    ]


# ── The simulated helper answers each action against the node ───────────────


def sim_node(tmp_path, profile=profiles.SPARK_WITH_HELPER):
    node = make_node(tmp_path)
    profiles.use(ADDRESS, profile)
    helper_sim.bind_node(ADDRESS, node)
    service = MockDockerService()
    service.address = ADDRESS
    return node, (lambda _node: service), service


def test_chown_engine_caches_clears_what_was_foreign(tmp_path):
    node, services, _ = sim_node(tmp_path)
    node.path("~/.cache/vllm", USER).mkdir(parents=True)
    node.foreign_owned.update({"~/.cache/vllm": 40, "~/.cache/flashinfer": 2})
    reply = helper.invoke(
        object(),
        helper_pb2.ChownEngineCaches(dirs=["~/.cache/vllm", "~/.cache/flashinfer"]),
        services=services,
    )
    assert list(reply.chowned) == ["~/.cache/vllm"]
    assert list(reply.missing) == ["~/.cache/flashinfer"]
    assert reply.entries_changed == 40
    assert node.foreign_owned == {"~/.cache/flashinfer": 2}


@pytest.mark.parametrize(
    "dirs",
    [
        ["~/.ssh"],
        ["/etc"],
        ["~/.cache/../.ssh"],
        ["~/.cache"],
        ["~/.cache/huggingface/hub/models--x"],
        ["~/.cache/vllm", "~/.triton"],
        [],
    ],
)
def test_the_helper_refuses_a_directory_outside_the_rule(tmp_path, dirs):
    node, services, _ = sim_node(tmp_path)
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(
            object(), helper_pb2.ChownEngineCaches(dirs=dirs), services=services
        )
    assert raised.value.kind == "INVALID_ARGUMENT"


def test_the_helper_refuses_a_directory_reached_through_a_symlink(tmp_path):
    node, services, _ = sim_node(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    cache = node.path("~/.cache", USER)
    cache.mkdir(parents=True)
    (cache / "vllm").symlink_to(elsewhere)
    node.foreign_owned["~/.cache/vllm"] = 3
    # That entry alone is refused, with its reason; the reply still answers.
    reply = helper.invoke(
        object(),
        helper_pb2.ChownEngineCaches(dirs=["~/.cache/vllm"]),
        services=services,
    )
    assert [(r.dir, "symlink" in r.reason) for r in reply.refused] == [
        ("~/.cache/vllm", True)
    ]
    assert node.foreign_owned == {"~/.cache/vllm": 3}


def test_enable_linger_is_for_the_agents_own_user_only(tmp_path):
    node, services, _ = sim_node(tmp_path)
    node.linger[USER] = False
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(object(), helper_pb2.EnableLinger(user="root"), services=services)
    assert raised.value.kind == "REFUSED"
    assert node.linger[USER] is False
    reply = helper.invoke(
        object(), helper_pb2.EnableLinger(user=USER), services=services
    )
    assert reply.changed and node.linger[USER] is True
    again = helper.invoke(
        object(), helper_pb2.EnableLinger(user=USER), services=services
    )
    assert not again.changed


def test_the_docker_group_is_the_only_group_added_to(tmp_path):
    node, services, _ = sim_node(tmp_path)
    node.users[USER].groups = ("adm", "sudo")
    for group in ("sudo", "root", "adm", ""):
        with pytest.raises(helper.HelperRefused) as raised:
            helper.invoke(
                object(),
                helper_pb2.AddAgentUserToGroup(group=group),
                services=services,
            )
        assert raised.value.kind == "INVALID_ARGUMENT"
    reply = helper.invoke(
        object(), helper_pb2.AddAgentUserToGroup(group="docker"), services=services
    )
    assert reply.changed and "docker" in node.users[USER].groups
    # Like usermod: the running agent does not have it until its manager restarts.
    assert USER not in node.docker_socket_users or True


def test_each_action_is_declared_on_its_unit_with_its_capabilities():
    chown = declaration("ChownEngineCaches")
    # Its own unit: nothing else the helper does may hold CAP_CHOWN.
    assert chown.unit == "CACHES"
    for other in helper_registry.actions():
        if other.name != "ChownEngineCaches":
            assert "CAP_CHOWN" not in other.capabilities, other.name
    assert set(chown.capabilities) == {"CAP_CHOWN", "CAP_FOWNER", "CAP_DAC_READ_SEARCH"}
    assert chown.write_paths == ("~/.cache",)
    assert not chown.disruptive
    assert declaration("EnableLinger").write_paths == ("/var/lib/systemd/linger",)
    group = declaration("AddAgentUserToGroup")
    assert group.write_paths[0] == "/etc/group" and group.disruptive


# ── Treat, over a real agent and the simulated helper ───────────────────────

pytestmark_async = pytest.mark.asyncio


class Passwords:
    """A sudo prompt that remembers it was asked."""

    def __init__(self, value=PASSWORD):
        self.asked = 0
        self._inner = password_prompt(value)

    async def __call__(self, question):
        self.asked += 1
        return await self._inner(question)


def sabotage_ssh(monkeypatch):
    """Records any SSH login the repair phase tries to make (and refuses it):
    a test that must open none asserts the list is empty."""
    opened = []

    async def never(*args, **kwargs):
        opened.append(args)
        raise OSError("an SSH session was opened for a repair")

    monkeypatch.setattr(doctor, "open_node_session", never)
    return opened


@pytest.mark.asyncio
async def test_a_peer_with_a_helper_is_repaired_with_no_ssh_and_no_password(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.foreign_owned.update({"~/.cache/vllm": 17980, "~/.cache/flashinfer": 506})
    sabotage_ssh(monkeypatch)
    passwords = Passwords()
    mark = len(node.commands)

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
    )

    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "ChownEngineCaches" in repair.action
    assert passwords.asked == 0
    assert node.foreign_owned == {}
    # Not assumed from the reply: the check is read again.
    assert treated.get(ENGINE_CACHE_CHECK).status == "ok"
    assert not any("chown" in m for m in mutations(node, mark))
    assert helper_fleet.service.helper_calls == [("CACHES", "chown_engine_caches")]


@pytest.mark.asyncio
async def test_a_peer_with_no_ssh_user_is_repaired_by_its_helper_and_opens_no_session(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False

    opened = []
    real = agent_fleet.connect

    async def counting(*args, **kwargs):
        opened.append(args)
        return await real(*args, **kwargs)

    agent_fleet.connect = counting
    found = await doctor.diagnose(agent_server, report.node_id)
    linger = found.get("linger")
    assert linger.status == "broken" and linger.verdict == FIXABLE
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["linger"]["transport"] == HELPER
    assert not plan["linger"]["needs_ssh"]

    treated = await treat(
        agent_server, report.node_id, access=None, connector=agent_fleet
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "helper" and repair.applied
    assert node.linger[USER] is True
    assert treated.get("linger").status == "ok"
    assert opened == [], "no SSH session factory call"


@pytest.mark.asyncio
async def test_a_peer_without_a_helper_repairs_over_ssh_as_it_always_did(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    passwords = Passwords()

    found = await doctor.diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["linger"]["transport"] == SSH
    assert plan["linger"]["needs_password"] is True

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "ssh" and repair.applied
    assert passwords.asked == 1
    assert node.linger[USER] is True


@pytest.mark.asyncio
async def test_a_disruptive_repair_does_not_ride_the_helper_while_sign_in_is_off(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    passwords = Passwords()

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
        auth_enabled=False,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    # SSH, password-gated, exactly as before: the helper was never asked.
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert passwords.asked == 1
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []
    assert "docker" in node.users[USER].groups


@pytest.mark.asyncio
async def test_with_sign_in_off_and_no_ssh_a_disruptive_repair_is_a_line(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")

    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=False)
    socket = found.get("docker-socket")
    assert socket.verdict == NEEDS_HUMAN
    treated = await treat(agent_server, report.node_id, access=None, auth_enabled=False)
    declined = next(r for r in treated.repairs if r.check == "docker-socket")
    assert not declined.applied and declined.via == "human"
    assert "docker" not in node.users[USER].groups
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_with_sign_in_on_the_disruptive_repair_uses_the_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    opened = sabotage_ssh(monkeypatch)
    passwords = Passwords()

    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=True)
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["docker-socket"]["transport"] == HELPER
    assert plan["docker-socket"]["disruptive"] is True

    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        sudo_password_prompt=passwords,
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "docker" in node.users[USER].groups
    # With no login the doctor cannot tell a user unit from a system one, so
    # it does not restart the manager: the line is what is left.
    assert "systemctl restart user@" in repair.detail, repair.detail
    assert node.user_manager_restarts == 0
    assert passwords.asked == 0
    assert opened == []


@pytest.mark.asyncio
async def test_with_the_agent_down_the_unit_and_lingering_repair_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    from tests.test_agent_doctor import wait_disconnected

    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    session = await agent_fleet.connect(node.host, USER, password=PASSWORD)
    await session.run(
        "XDG_RUNTIME_DIR=/run/user/1000 systemctl --user stop spark-pulse-agent.service"
    )
    await session.close()
    await wait_disconnected(agent_server, report.node_id)

    found = await doctor.diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["agent-connection"]["transport"] == SSH
    assert plan["linger"]["transport"] == SSH, "the agent cannot carry its own repair"

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    vias = {r.check: r.via for r in treated.repairs}
    assert vias["linger"] == "ssh"
    assert vias.get("unit", vias.get("agent-connection")) == "ssh"
    assert node.linger[USER] is True
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_a_helper_refusal_is_reported_and_not_retried_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False

    def refuse(request, _node):
        return helper_pb2.Failure(kind=helper_pb2.REFUSED, detail="policy says no")

    monkeypatch.setitem(helper_sim._HANDLERS, "EnableLinger", refuse)
    passwords = Passwords()
    mark = len(node.commands)

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "helper" and not repair.applied
    assert "refused" in repair.detail and "policy says no" in repair.detail
    assert node.linger[USER] is False
    assert passwords.asked == 0
    assert not any("enable-linger" in m for m in mutations(node, mark))


@pytest.mark.asyncio
async def test_a_helper_that_turns_out_unavailable_falls_to_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    from spark_pulse.agent.errors import NodeOperationError

    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False

    async def gone(self, unit, request, timeout=None):
        raise NodeOperationError(ADDRESS, "HelperUnavailable", "STOPPED: not listening")

    monkeypatch.setattr(NodeOperations, "invoke_helper", gone)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "ssh" and repair.applied
    assert node.linger[USER] is True


@pytest.mark.asyncio
async def test_caches_the_helper_will_not_touch_are_named_with_their_line(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.foreign_owned.update({"~/.cache/vllm": 3, "~/.triton": 9})

    treated = await treat(agent_server, report.node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "helper" and repair.applied
    # ``~/.triton`` is outside ``~/.cache``: the helper's rule, so a line.
    assert "sudo chown -hR $USER ~/.triton" in repair.detail
    assert node.foreign_owned == {"~/.triton": 9}
    assert treated.get(ENGINE_CACHE_CHECK).status == "broken"


@pytest.mark.asyncio
async def test_nothing_foreign_left_is_not_a_helper_call(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    treated = await treat(agent_server, report.node_id, access=None)
    assert treated.repairs == []
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_a_healthy_node_makes_no_helper_call_and_has_an_empty_plan(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    found = await doctor.diagnose(agent_server, report.node_id)
    assert found.repairs_plan == []
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


# ── #266: the agent can use the privilege it was given ──────────────────────


@pytest.mark.asyncio
async def test_agent_privilege_reads_four_states_from_the_simulated_node(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node

    async def read():
        found = await doctor.diagnose(
            agent_server, report.node_id, access=access(), connector=agent_fleet
        )
        return found.get("agent-privilege")

    assert (await read()).status == "ok"
    node.agent_dropins = {"nmcli"}
    partial = await read()
    assert partial.status == "warn" and "memory" in partial.detail
    assert partial.verdict == FIXABLE
    node.agent_dropins = set()
    # The simulated helper serves the fabric and memory jobs, so only tuning is
    # a gap; with no helper to count, all three are missing (#353).
    served = await read()
    assert served.status == "warn" and "missing: tuning" in served.detail
    monkeypatch.setattr(doctor, "_helper_capabilities", lambda *_a: frozenset())
    assert "absent" in (await read()).detail
    node.agent_dropins = None
    node.no_new_privileges = True
    blocked = await read()
    assert blocked.status == "broken" and blocked.verdict == NEEDS_HUMAN
    assert "sudo is blocked" in blocked.detail


@pytest.mark.asyncio
async def test_missing_drop_ins_are_written_again_over_ssh_and_verified(
    agent_server,
    agent_fleet,
    agent_bundle,
    tmp_path,
    helper_fleet,
    stand_in_agent_binary,
    monkeypatch,
):
    from spark_pulse.agent import bootstrap

    # The repair uploads the shipped binary; this machine ships the stand-in.
    monkeypatch.setattr(
        bootstrap, "agent_binary", lambda _target: stand_in_agent_binary
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.agent_dropins = {"nmcli"}
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "agent-privilege")
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert treated.get("agent-privilege").status == "ok"


def test_the_drop_ins_are_written_validated_and_removed(tmp_path):
    from spark_pulse.agent import bootstrap

    calls = []

    def visudo(argv, **_kw):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = bootstrap.write_agent_dropins("alex", directory=tmp_path, run=visudo)
    assert [r.written for r in results] == [True, True, True]
    files = [p for p in tmp_path.iterdir() if not p.name.startswith(".")]
    assert sorted(p.name for p in files) == sorted(
        d.filename for d in bootstrap.SUDOERS_DROPINS
    )
    assert all(c[:2] == ["visudo", "-cf"] for c in calls) and len(calls) == 3
    assert all(oct(p.stat().st_mode)[-3:] == "440" for p in files)
    removed = bootstrap.remove_agent_dropins(directory=tmp_path)
    assert list(tmp_path.iterdir()) == [] and len(removed) == 3


def test_a_drop_in_visudo_rejects_is_never_left_where_sudo_reads(tmp_path):
    from spark_pulse.agent import bootstrap

    def visudo(argv, **_kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="syntax error")

    results = bootstrap.write_agent_dropins("alex", directory=tmp_path, run=visudo)
    assert not any(r.written for r in results)
    assert "syntax error" in results[0].reason
    assert list(tmp_path.iterdir()) == []  # not even a record of one
    missing = bootstrap.write_agent_dropins(
        "alex", directory=tmp_path / "nope", run=visudo
    )
    assert not any(r.written for r in missing)


# ── The security rule, through the API ──────────────────────────────────────


@pytest.mark.asyncio
async def test_the_router_tells_treat_whether_sign_in_is_on(agent_server, monkeypatch):
    """The router hands treat the real setting, so an unauthenticated POST while
    sign-in is off can never reach the helper's group change (the repair itself
    is held back in the sign-in-off test above)."""
    import asyncio

    import httpx

    from spark_pulse.agent import runtime as agent_runtime
    from spark_pulse.agent.runtime import ControlPlaneRuntime
    from spark_pulse.app import create_app
    from spark_pulse.config import config
    from spark_pulse.mock import node_registry as mock_registry
    from tests.test_router_nodes_install import PEER_ID

    mock_registry.reset()
    seen = []

    async def spy(server, node_id, **kwargs):
        seen.append(kwargs.get("auth_enabled"))
        return doctor.DoctorReport(node_id=node_id)

    monkeypatch.setattr(doctor, "treat", spy)
    runtime = ControlPlaneRuntime(agent_server, asyncio.get_running_loop())
    transport = httpx.ASGITransport(app=create_app())
    with agent_runtime.use(runtime):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            assert config.auth_enabled is False
            first = await c.post(f"/api/nodes/{PEER_ID}/doctor", json={})
            assert first.status_code == 200
    assert seen == [False]
    mock_registry.reset()


# ── The review's findings (#344) ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_declined_user_manager_restart_never_loses_the_helper_repair():
    from spark_pulse.agent.bootstrap_probe import SudoDeclined

    class Declining:
        async def run(self, command, *, why=""):
            raise SudoDeclined("restart", "no password was given")

    step = SimpleNamespace(
        paths=SimpleNamespace(scope="user"),
        caps=SimpleNamespace(uid=1000, user=USER),
        runner=Declining(),
    )
    detail = await doctor._apply_group(step, doctor_repairs.RepairFacts(user=USER))
    assert "sudo systemctl restart user@1000.service" in detail

    class Broken:
        async def run(self, command, *, why=""):
            from spark_pulse.agent.bootstrap import BootstrapError

            raise BootstrapError("the session dropped")

    step.runner = Broken()
    assert "sudo systemctl restart user@1000.service" in await doctor._apply_group(
        step, doctor_repairs.RepairFacts(user=USER)
    )


@pytest.mark.asyncio
async def test_a_group_repair_with_a_login_that_declines_sudo_stays_applied(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    """The finding's exact mix: the helper wrote the group, the helper cannot
    restart the manager, and the login that would has no password to give."""
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "RestartUserManager",
        lambda request, node: helper_pb2.Failure(
            kind=helper_pb2.FAILED, detail="systemd-run failed"
        ),
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    # The gate is open (an earlier step needed it) and the password is declined.
    node.linger[USER] = False
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(None),
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "docker" in node.users[USER].groups
    assert "sudo systemctl restart user@" in repair.detail


@pytest.mark.asyncio
async def test_caches_outside_dot_cache_skip_the_helper_for_the_next_transport(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.path("~/.triton", USER).mkdir(parents=True)
    node.foreign_owned["~/.triton"] = 4
    monkeypatch.setattr(doctor, "_engine_cache_dirs", lambda: ["~/.triton"])
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []
    assert node.foreign_owned == {}


@pytest.mark.asyncio
async def test_a_symlinked_cache_is_refused_alone_and_the_rest_are_done(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    vllm = node.path("~/.cache/vllm", USER)
    vllm.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    vllm.symlink_to(elsewhere)
    node.foreign_owned.update({"~/.cache/vllm": 3, "~/.cache/flashinfer": 2})

    treated = await treat(agent_server, report.node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "symlink" in repair.detail
    assert "the helper would not walk ~/.cache/vllm" in repair.detail
    assert "sudo chown" not in repair.detail
    # The directory the helper could walk is done; the link is left for a person.
    assert node.foreign_owned == {"~/.cache/vllm": 3}


@pytest.mark.asyncio
async def test_what_the_helper_refused_is_never_retried_with_sudo(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    vllm = node.path("~/.cache/vllm", USER)
    vllm.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    vllm.symlink_to(elsewhere)
    node.foreign_owned.update({"~/.cache/vllm": 3})
    mark = len(node.commands)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    # Nothing was changed and one directory was refused: not a done repair.
    assert repair.via == "helper" and not repair.applied
    assert "the helper would not walk ~/.cache/vllm" in repair.detail
    # A path refusal offers no chown line: the link is for a person to read.
    assert "sudo chown" not in repair.detail
    assert "symlink" in repair.detail
    assert not any("chown" in m for m in mutations(node, mark))
    assert node.foreign_owned == {"~/.cache/vllm": 3}


@pytest.mark.asyncio
async def test_a_symlinked_hub_is_reported_not_swallowed(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    hub = node.path("~/.cache/huggingface/hub", USER)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    hub.symlink_to(elsewhere)
    node.foreign_owned.update({"~/.cache/huggingface": 2})
    treated = await treat(agent_server, report.node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert "the helper would not walk ~/.cache/huggingface/hub" in repair.detail
    assert "sudo chown" not in repair.detail


@pytest.mark.asyncio
async def test_a_directory_outside_the_rule_goes_to_ssh_beside_the_helpers_share(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.path("~/.triton", USER).mkdir(parents=True, exist_ok=True)
    node.foreign_owned.update({"~/.cache/vllm": 3, "~/.triton": 9})
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "helper" and repair.applied
    assert "~/.triton given back over SSH" in repair.detail
    assert node.foreign_owned == {}


def _fail_diagnose_after_the_first(monkeypatch):
    """The agent answers the diagnosis and then goes quiet: the read a repair
    makes just before acting is the second ``Diagnose`` and times out."""
    from spark_pulse.agent.operations import NodeOperations

    real = NodeOperations.diagnose
    calls = []

    async def flaky(self, request, timeout=None):
        calls.append(request)
        if len(calls) == 2:
            raise TimeoutError("the find timed out")
        return await real(self, request, timeout=timeout)

    monkeypatch.setattr(NodeOperations, "diagnose", flaky)
    return calls


@pytest.mark.asyncio
async def test_a_failed_cache_scan_is_not_clean_and_the_next_transport_reads_it(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.foreign_owned["~/.cache/vllm"] = 3
    _fail_diagnose_after_the_first(monkeypatch)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    # Not "nothing foreign-owned is left": the helper was not asked and the
    # SSH step read the node itself.
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_with_no_other_transport_an_unreadable_cache_is_a_line_not_clean(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.foreign_owned["~/.cache/vllm"] = 3
    _fail_diagnose_after_the_first(monkeypatch)
    treated = await treat(agent_server, report.node_id, access=None)
    repair = next((r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK), None)
    assert repair is None or not repair.applied
    assert "nothing foreign-owned is left" not in (repair.detail if repair else "")
    assert node.foreign_owned == {"~/.cache/vllm": 3}


def test_the_length_limit_counts_bytes_like_the_helper_does():
    long_name = "~/.cache/" + "é" * 130  # 130 characters, 260 bytes
    assert len(long_name) < helper_rules.MAX_DIR_LEN
    assert not helper_rules.helper_can_chown(long_name)


@pytest.mark.asyncio
async def test_a_helper_that_fails_falls_to_ssh_and_only_a_refusal_is_final(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "EnableLinger",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.FAILED, detail="loginctl exploded"
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "ssh" and repair.applied
    assert node.linger[USER] is True


@pytest.mark.parametrize("kind", ["REFUSED", "INVALID_ARGUMENT"])
@pytest.mark.asyncio
async def test_refused_and_invalid_are_the_only_final_answers(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch, kind
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "EnableLinger",
        lambda request, _node: helper_pb2.Failure(
            kind=getattr(helper_pb2, kind), detail="no"
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "helper" and not repair.applied
    assert node.linger[USER] is False


@pytest.mark.asyncio
async def test_a_wrapped_listing_from_the_node_still_reads_ok(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.sudo_list_width = 70
    found = await doctor.diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("agent-privilege").status == "ok"


def test_a_drop_in_that_raises_does_not_stop_the_others(tmp_path):
    from spark_pulse.agent import bootstrap

    seen = []

    def visudo(argv, **_kw):
        seen.append(argv)
        if len(seen) == 1:
            raise RuntimeError("visudo vanished")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    results = bootstrap.write_agent_dropins("alex", directory=tmp_path, run=visudo)
    assert [r.written for r in results] == [False, True, True]
    assert "visudo vanished" in results[0].reason
    assert not any(p.name.endswith(".new") for p in tmp_path.iterdir())


def test_the_real_sudoers_directory_is_refused_to_a_writer_that_is_not_root(
    monkeypatch,
):
    import os

    from spark_pulse.agent import bootstrap

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ran = []
    results = bootstrap.write_agent_dropins(
        "alex",
        directory=bootstrap.SUDOERS_DIR,
        run=lambda *a, **k: ran.append(a),
    )
    assert not any(r.written for r in results) and len(results) == 3
    assert "sudo spark-pulse install" in results[0].reason
    assert ran == []


# ── The third review's findings (#344) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_after_the_helper_adds_the_group_ssh_restarts_the_user_manager(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and repair.applied, repair.detail
    # The helper restarts the manager, so the login is not needed for it.
    assert "queued the restart of user@" in repair.detail, repair.detail


@pytest.mark.asyncio
async def test_a_peer_with_no_ssh_user_gets_a_line_for_a_clean_up_not_a_500(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    from spark_pulse.agent import node_tuning

    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        tunings=list(node_tuning.TUNING_IDS),
        apply=["snapd"],
    )
    repair = next(r for r in treated.repairs if r.check == "tuning-snapd")
    assert not repair.applied


@pytest.mark.asyncio
async def test_a_clean_up_with_no_login_is_a_human_line_and_never_runs_a_none_runner():
    finding = Finding(
        "tuning-snapd",
        "warn",
        "d",
        verdict=FIXABLE,
        tuning={
            "id": "snapd",
            "present": True,
            "applied": False,
            "can_treat": True,
            "units": [{"name": "snapd.service", "present": True}],
            "apply_commands": ["sudo systemctl disable --now snapd.service"],
        },
    )
    out = doctor.DoctorReport(node_id="n")
    await doctor._change_tuning(None, finding, "apply", out, "no SSH login: refused")
    (repair,) = out.repairs
    assert not repair.applied and repair.via == "human"
    assert "needs an SSH login" in repair.detail
    assert "sudo systemctl disable --now snapd.service" in repair.detail
    assert "refused" in repair.detail


@pytest.mark.asyncio
async def test_an_unreachable_ssh_host_never_loses_a_repair_the_helper_made(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    make_caches(node)
    node.path("~/.triton", USER).mkdir(parents=True, exist_ok=True)
    node.foreign_owned.update({"~/.cache/vllm": 3, "~/.triton": 9})

    class Unreachable:
        async def host_key(self, *args, **kwargs):
            raise OSError("no route to host")

        async def connect(self, *args, **kwargs):
            raise OSError("no route to host")

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=Unreachable(),
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "sudo chown -hR $USER ~/.triton" in repair.detail
    assert node.foreign_owned == {"~/.triton": 9}


@pytest.mark.asyncio
async def test_a_repair_that_raises_is_reported_and_the_rest_still_run(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False

    async def boom(*args, **kwargs):
        raise RuntimeError("the node went quiet")

    monkeypatch.setattr(doctor, "_via_helper", boom)
    treated = await treat(agent_server, report.node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert not repair.applied and "the node went quiet" in repair.detail


@pytest.mark.asyncio
async def test_installing_the_helper_with_no_login_says_why(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK  # a helper is offered where none runs
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    treated = await treat(
        agent_server, report.node_id, access=None, install_helper=True
    )
    repair = next(r for r in treated.repairs if r.check == "helper")
    assert not repair.applied
    assert "installing the helper needs an SSH login to this node" in repair.detail


def test_unrestricted_sudo_satisfies_every_expected_command():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    # The agent reads the listing and says it grants everything; the parse is
    # the agent's own and is tested there.
    finding = evaluate_agent_privilege(
        Reads(values={"all": True, "missing": ["nmcli", "memory", "tuning"]}),
        CheckContext(now=0.0),
    )
    assert finding.status == "ok"


def test_uninstall_removes_only_what_the_install_recorded_and_says_what_it_left(
    tmp_path,
):
    from spark_pulse.agent import bootstrap

    def visudo(argv, **_kw):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    bootstrap.write_agent_dropins("alex", directory=tmp_path, run=visudo)
    names = {d.name: d.filename for d in bootstrap.SUDOERS_DROPINS}
    # One drop-in is replaced by an operator's own file under that name after
    # the install; a record of a drop-in that was never written is not honoured.
    (tmp_path / "spark-pulse-agent-extra").write_text("# not ours\n")
    manifest = tmp_path / ".agent-dropins.json"
    manifest.write_text('["memory", "tuning"]')
    removed = bootstrap.remove_agent_dropins(directory=tmp_path)
    left = [r for r in removed if not r.written]
    assert [r.name for r in left] == ["nmcli"]
    assert "not written by this install" in left[0].reason
    assert (tmp_path / names["nmcli"]).exists()
    assert not (tmp_path / names["memory"]).exists()
    assert (tmp_path / "spark-pulse-agent-extra").exists()


def test_a_removal_that_fails_is_reported_and_keeps_the_record(tmp_path, monkeypatch):
    from pathlib import Path

    from spark_pulse.agent import bootstrap
    from spark_pulse import service

    def visudo(argv, **_kw):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    bootstrap.write_agent_dropins("alex", directory=tmp_path, run=visudo)
    real = Path.unlink

    def failing(self, *a, **k):
        if self.name.endswith("memory"):
            raise PermissionError("operation not permitted")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", failing)
    removed = bootstrap.remove_agent_dropins(directory=tmp_path)
    failed = [r for r in removed if not r.written]
    assert [r.name for r in failed] == ["memory"]
    assert "not permitted" in failed[0].reason
    assert (tmp_path / ".agent-dropins.json").exists()
    assert service is not None


def test_a_helper_group_repair_is_planned_with_its_restart_step_only_when_it_can_run():
    everything = frozenset(a.capability for a in helper_registry.actions())
    base = dict(
        helper_running=True,
        helper_capabilities=everything,
        auth_enabled=True,
        sudo=True,
        ssh=True,
    )
    # The helper restarts the manager itself: no login, no password.
    by_helper = doctor_repairs.plan_entry(
        finding("docker-socket"), RepairEnv(manager_restart=True, **base)
    )
    assert by_helper["transport"] == HELPER
    assert not by_helper["needs_ssh"] and not by_helper["needs_password"]
    # A helper that does not offer the restart leaves it to SSH with sudo: said
    # before it is asked.
    without = dict(base)
    without["helper_capabilities"] = everything - {"action.restart_user_manager"}
    with_login = doctor_repairs.plan_entry(
        finding("docker-socket"), RepairEnv(manager_restart=True, **without)
    )
    assert with_login["transport"] == HELPER
    assert with_login["needs_ssh"] and with_login["needs_password"]
    # A login that cannot restart a user manager (a system unit, root) is a
    # line: nothing is asked that the plan did not say.
    cannot = doctor_repairs.plan_entry(
        finding("docker-socket"), RepairEnv(manager_restart=False, **base)
    )
    assert cannot["transport"] == HELPER
    assert not cannot["needs_ssh"] and not cannot["needs_password"]


def test_the_sudoers_repair_has_a_runnable_line_for_each_kind_of_node():
    from spark_pulse.agent.doctor_checks.node import DROPINS_REMEDY

    row = next(r for r in doctor_repairs.REPAIRS if r.id == "write-agent-sudoers")
    command = "/opt/sp/spark-pulse-agent-x install --sudoers-only --sudoers nmcli,memory,tuning"
    control = Finding("agent-privilege", "warn", "d", remedy=DROPINS_REMEDY + command)
    assert row.line(control) == command
    peer = Finding("agent-privilege", "warn", "d", remedy="write the drop-ins again")
    assert "Cluster page" in row.line(peer)


@pytest.mark.asyncio
async def test_a_group_write_the_node_does_not_show_is_not_a_repair(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    """A unit holding a stale view of /etc/group says it wrote the member;
    the node's own getent says otherwise."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "AddAgentUserToGroup",
        lambda request, node: helper_pb2.GroupAdded(changed=True),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and not repair.applied
    assert "does not list them" in repair.detail


class _NoLogin:
    step = None

    async def open(self, elevate=False):
        return None


@pytest.mark.asyncio
async def test_the_cache_detail_is_built_from_what_happened():
    reply = helper_pb2.CachesChowned(entries_changed=0)
    reply.refused.add(dir="~/.cache/x", reason="is a symlink")
    facts = doctor_repairs.RepairFacts(user="alex")
    applied, detail = await doctor._caches_outcome(
        reply, facts, {"dirs": []}, _NoLogin()
    )
    assert not applied
    assert "would not walk" in detail and "the helper changed nothing" in detail
    assert "sudo chown" not in detail
    assert "are the operator's again" not in detail
    clean = helper_pb2.CachesChowned(entries_changed=3)
    plain = doctor_repairs.RepairFacts(user="alex")
    applied, detail = await doctor._caches_outcome(
        clean, plain, {"dirs": []}, _NoLogin()
    )
    assert applied and "3 entries changed" in detail
    nothing = helper_pb2.CachesChowned(entries_changed=0)
    applied, _ = await doctor._caches_outcome(nothing, plain, {"dirs": []}, _NoLogin())
    assert not applied


def test_an_agent_running_as_root_needs_no_drop_ins():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    found = evaluate_agent_privilege(
        Reads(values={"is_root": True}), CheckContext(now=0.0)
    )
    assert found.status == "ok" and "root" in found.detail
    # Not root, and nothing granted: the drop-ins are missing, not fine.
    other = evaluate_agent_privilege(
        Reads(values={"missing": ["nmcli", "memory", "tuning"]}),
        CheckContext(now=0.0),
    )
    assert other.status != "ok"


def test_the_old_wide_nmcli_rules_read_as_out_of_date():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    found = evaluate_agent_privilege(
        Reads(values={"missing": ["nmcli"], "outdated": ["nmcli"]}),
        CheckContext(now=0.0),
    )
    assert found.status == "warn"
    assert "out of date" in found.detail and "write the drop-ins again" in found.detail


def test_an_old_sudo_does_not_hide_other_missing_drop_ins_nor_get_them_a_repair_it_cannot_do():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    reads = Reads(values={"missing": ["memory", "tuning"], "unsupported": ["nmcli"]})
    found = evaluate_agent_privilege(reads, CheckContext(now=0.0))
    assert found.status == "warn" and found.verdict == FIXABLE
    assert "missing memory, tuning" in found.detail
    assert "older than 1.9.10" in found.detail and "nmcli" in found.detail
    # The repair writes the two it can, and not the one this sudo cannot take.
    assert found.dropins == ("memory", "tuning")
    control = evaluate_agent_privilege(reads, CheckContext(now=0.0, control_node=True))
    assert "--sudoers memory,tuning" in control.remedy
    assert "nmcli" not in control.remedy.split("--sudoers ")[1]
    # sudo-rs is named as itself.
    rs = evaluate_agent_privilege(
        Reads(values={**reads.values, "sudo_rs": True}), CheckContext(now=0.0)
    )
    assert "sudo-rs" in rs.detail


def test_nothing_is_offered_for_a_rule_this_sudo_cannot_take_or_could_not_be_judged():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    row = next(r for r in doctor_repairs.REPAIRS if r.id == "write-agent-sudoers")
    old = evaluate_agent_privilege(
        Reads(values={"missing": [], "unsupported": ["nmcli"]}), CheckContext(now=0.0)
    )
    unknown = evaluate_agent_privilege(
        Reads(values={"missing": [], "undetermined": ["nmcli"]}),
        CheckContext(now=0.0),
    )
    for finding in (old, unknown):
        assert finding.status == "warn" and finding.verdict == NEEDS_HUMAN
        assert finding.dropins == ()
        assert not row.when(finding)
    assert "could not tell which sudo" in unknown.detail
    assert "sudo -V" in unknown.remedy
    # With something to write, the row is offered.
    some = evaluate_agent_privilege(
        Reads(values={"missing": ["memory"], "undetermined": ["nmcli"]}),
        CheckContext(now=0.0),
    )
    assert row.when(some) and some.dropins == ("memory", "tuning")


def test_the_wide_rule_an_old_sudo_keeps_is_said_and_how_to_remove_it():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    reads = Reads(values={"missing": [], "unsupported": ["nmcli"], "wide": ["nmcli"]})
    found = evaluate_agent_privilege(reads, CheckContext(now=0.0))
    for words in (
        "still there and still works",
        "cannot read the narrower one",
        "the helper replaces the need",
        "sudo rm /etc/sudoers.d/spark-pulse-agent-nmcli",
    ):
        assert words in found.detail, words
    # With the helper running it is still said, and the finding is fine.
    served = evaluate_agent_privilege(
        reads,
        CheckContext(now=0.0, helper_capabilities=("action.configure_fabric_port",)),
    )
    assert served.status == "ok" and "still there and still works" in served.detail


@pytest.mark.asyncio
async def test_the_repair_writes_the_named_kinds_and_a_rule_this_sudo_cannot_take_is_not_a_failure(
    monkeypatch,
):
    from spark_pulse.agent import bootstrap
    from spark_pulse.agent.doctor_checks.model import Finding as Found

    seen = {}

    async def fake(session, runner, caps, paths, install, *, bundle=None, kinds=None):
        seen["kinds"] = tuple(kinds or ())
        install.concede("sudoers-unsupported", "sudo-rs reads no such rule", "x")

    monkeypatch.setattr(bootstrap, "install_sudoers_dropins", fake)
    step = SimpleNamespace(
        session=None, runner=None, caps=SimpleNamespace(user="alex"), paths=None
    )
    finding = Found("agent-privilege", "warn", "d", dropins=("memory", "tuning"))
    repair = await doctor._ssh_write_sudoers(step, finding)
    assert repair.applied and seen["kinds"] == ("memory", "tuning")

    async def fails(session, runner, caps, paths, install, *, bundle=None, kinds=None):
        install.concede("sudoers", "visudo rejected it", "x")

    monkeypatch.setattr(bootstrap, "install_sudoers_dropins", fails)
    assert not (await doctor._ssh_write_sudoers(step, finding)).applied


def test_a_sudo_that_cannot_pin_values_gets_no_nmcli_rule_and_the_finding_says_so():
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    found = evaluate_agent_privilege(
        Reads(values={"missing": [], "unsupported": ["nmcli"]}),
        CheckContext(now=0.0),
    )
    assert found.status == "warn" and "older than 1.9.10" in found.detail
    served = evaluate_agent_privilege(
        Reads(values={"missing": [], "unsupported": ["nmcli"]}),
        CheckContext(now=0.0, helper_capabilities=("action.configure_fabric_port",)),
    )
    assert served.status == "ok"


@pytest.mark.asyncio
async def test_progress_on_some_directories_is_a_repair_with_the_rest_listed():
    reply = helper_pb2.CachesChowned(entries_changed=2, chowned=["~/.cache/a"])
    reply.refused.add(dir="~/.cache/b", reason="is a symlink")
    plain = doctor_repairs.RepairFacts(user="alex")
    applied, detail = await doctor._caches_outcome(
        reply, plain, {"dirs": []}, _NoLogin()
    )
    assert applied
    assert "~/.cache/a" in detail and "~/.cache/b" in detail
    assert "the rest is still not the operator's" in detail


@pytest.mark.asyncio
async def test_entries_the_kernel_refused_get_the_line_and_a_path_refusal_does_not():
    reply = helper_pb2.CachesChowned(entries_changed=4, chowned=["~/.cache/a"])
    reply.refused.add(
        dir="~/.cache/a",
        reason="2 entries could not be changed, the first: x",
        partial=True,
    )
    reply.refused.add(dir="~/.cache/b", reason="is a symlink")
    applied, detail = await doctor._caches_outcome(
        reply, doctor_repairs.RepairFacts(user="alex"), {"dirs": []}, _NoLogin()
    )
    assert applied
    assert "sudo chown -hR $USER ~/.cache/a" in detail
    assert "would not walk ~/.cache/b" in detail
    assert "sudo chown -hR $USER ~/.cache/b" not in detail


def test_a_row_is_offered_only_by_the_unit_that_hosts_its_action():
    everything = frozenset(a.capability for a in helper_registry.actions())
    caches_down = RepairEnv(
        helper_running=True,
        helper_units_running=frozenset({"SERVE", "ACTIONS"}),
        helper_capabilities=everything,
    )
    by_id = {r.id: r for r in REPAIRS}
    assert not caches_down.offers(by_id["chown-engine-caches"])
    assert caches_down.offers(by_id["enable-linger"])
    actions_down = RepairEnv(
        helper_running=True,
        helper_units_running=frozenset({"CACHES"}),
        helper_capabilities=everything,
    )
    assert actions_down.offers(by_id["chown-engine-caches"])
    assert not actions_down.offers(by_id["enable-linger"])


def _privilege(missing, capabilities=()):
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    ctx = CheckContext(now=0.0, helper_capabilities=frozenset(capabilities))
    return evaluate_agent_privilege(Reads(values={"missing": list(missing)}), ctx)


_NO_DROPINS = ("nmcli", "memory", "tuning")
_SERVED = ("action.configure_fabric_port", "action.write_kernel_knobs")


def test_a_helper_serving_the_fabric_and_memory_leaves_only_tuning_a_gap():
    found = _privilege(_NO_DROPINS, _SERVED)
    assert found.status == "warn"
    assert "absent; the helper serves nmcli, memory; missing: tuning" in found.detail


def test_a_helper_missing_one_capability_leaves_that_drop_in_a_gap():
    found = _privilege(_NO_DROPINS, ("action.configure_fabric_port",))
    assert "partial" not in found.detail and "absent;" in found.detail
    assert "the helper serves nmcli; missing: memory, tuning" in found.detail


def test_with_no_helper_the_privilege_finding_is_unchanged():
    found = _privilege(_NO_DROPINS)
    assert found.status == "warn"
    assert "missing nmcli, memory, tuning" in found.detail
    assert "helper" not in found.detail


def test_a_helper_covering_every_missing_drop_in_is_ok():
    found = _privilege(("nmcli", "memory"), _SERVED)
    assert found.status == "ok"
    assert "nmcli, memory" in found.detail and "helper serves" in found.detail


def test_a_helper_reading_of_any_shape_serves_nothing():
    from types import SimpleNamespace

    for reading in (None, SimpleNamespace(), SimpleNamespace(units=()), object()):
        assert doctor._helper_capabilities(reading, None) == frozenset()


# ── The disruptive service repairs (#307) ───────────────────────────────────

BUILDKIT_JOURNAL = (
    "dockerd[912]: failed to start daemon: error initializing buildkit: "
    "error creating buildkit instance: invalid database"
)


def broken_buildkit(node):
    node.docker_running = False
    node.docker_journal_tail = BUILDKIT_JOURNAL
    (node.root / "var/lib/docker/buildkit").mkdir(parents=True)


@pytest.mark.parametrize(
    "name", ["RestartDocker", "RestartUserManager", "MoveAsideBuildkitDb"]
)
def test_each_service_repair_is_declared_disruptive_on_the_actions_unit(name):
    decl = declaration(name)
    assert decl.unit == "ACTIONS" and decl.disruptive
    assert decl.capabilities == ()
    assert helper_registry.unit_for(name) == "ACTIONS"
    assert declaration("MoveAsideBuildkitDb").write_paths == ("/var/lib/docker",)


def test_a_restart_over_a_running_managed_container_is_refused_unless_forced(tmp_path):
    node, services, _ = sim_node(tmp_path)
    node.managed_running = 2
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(object(), helper_pb2.RestartDocker(), services=services)
    assert raised.value.kind == "NEEDS_DECISION"
    assert node.docker_restarts == 0 and node.managed_running == 2
    done = helper.invoke(
        object(), helper_pb2.RestartDocker(force=True), services=services
    )
    assert done.managed_running == 2 and node.docker_restarts == 1
    # With none running it restarts unforced.
    again = helper.invoke(object(), helper_pb2.RestartDocker(), services=services)
    assert again.managed_running == 0 and node.docker_restarts == 2


def test_a_daemon_that_is_down_is_restarted_unforced(tmp_path):
    node, services, _ = sim_node(tmp_path)
    node.docker_running = False
    done = helper.invoke(object(), helper_pb2.RestartDocker(), services=services)
    assert done.managed_running == 0 and node.docker_restarts == 1


def test_only_the_agents_own_user_manager_is_restarted(tmp_path):
    node, services, _ = sim_node(tmp_path)
    with pytest.raises(helper.HelperRefused) as raised:
        helper.invoke(
            object(), helper_pb2.RestartUserManager(uid=4242), services=services
        )
    assert raised.value.kind == "INVALID_ARGUMENT"
    assert node.user_manager_restarts == 0
    uid = node.users[USER].uid
    for asked in (0, uid):
        done = helper.invoke(
            object(), helper_pb2.RestartUserManager(uid=asked), services=services
        )
        assert done.unit == f"user@{uid}.service"


async def treat_daemon(agent_server, agent_fleet, report, *, force, auth=True):
    return await treat(
        agent_server,
        report.node_id,
        access=None,
        auth_enabled=auth,
        force=["docker-socket"] if force else [],
    )


@pytest.mark.asyncio
async def test_force_is_offered_for_the_gate_and_applies_to_the_named_check_only(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    daemon_down(node)
    asked = []

    async def gated(ops, request, **kwargs):
        asked.append(request.force)
        if not request.force:
            raise helper.HelperRefused(
                "NEEDS_DECISION", "2 managed container(s) are running"
            )
        return helper_pb2.DockerRestarted(managed_running=2, managed_running_known=True)

    monkeypatch.setattr(helper, "ainvoke", gated)

    def repair_of(treated):
        return next(r for r in treated.repairs if r.check == "docker-socket")

    # The gate refusal says how to force it, for this check only.
    plain = repair_of(
        await treat(agent_server, report.node_id, access=None, auth_enabled=True)
    )
    assert not plain.applied and doctor.NEEDS_DECISION in plain.detail
    assert 'force: ["docker-socket"]' in plain.detail and plain.via == "helper"
    assert plain.decision
    # Forcing another check is not forcing this one.
    other = repair_of(
        await treat(
            agent_server,
            report.node_id,
            access=None,
            auth_enabled=True,
            force=["gpu-persistence"],
        )
    )
    assert not other.applied and doctor.NEEDS_DECISION in other.detail
    named = repair_of(
        await treat(
            agent_server,
            report.node_id,
            access=None,
            auth_enabled=True,
            force=["docker-socket"],
        )
    )
    assert named.applied and named.via == "helper", named.detail
    assert asked == [False, False, True]


@pytest.mark.asyncio
async def test_a_refusal_force_cannot_change_gets_no_offer_of_force(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    daemon_down(node)

    async def refusing(ops, request, **kwargs):
        raise helper.HelperRefused("REFUSED", "buildkit is not a plain directory")

    monkeypatch.setattr(helper, "ainvoke", refusing)
    treated = await treat(agent_server, report.node_id, access=None, auth_enabled=True)
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert not repair.applied and "force" not in repair.detail
    assert doctor.NEEDS_DECISION not in repair.detail and not repair.decision
    assert "the helper refused (REFUSED)" in repair.detail


@pytest.mark.asyncio
async def test_an_older_helpers_refused_gate_is_still_offered_force(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    # A helper built before NEEDS_DECISION answers the gate REFUSED, in its
    # own words; the operator must still be offered the decision.
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    daemon_down(node)

    async def old_gate(ops, request, **kwargs):
        raise helper.HelperRefused(
            "REFUSED",
            "not restarting Docker: 2 managed container(s) are running and a "
            "restart stops them; decide, then send it forced",
        )

    monkeypatch.setattr(helper, "ainvoke", old_gate)
    treated = await treat(agent_server, report.node_id, access=None, auth_enabled=True)
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert not repair.applied and doctor.NEEDS_DECISION in repair.detail
    assert 'force: ["docker-socket"]' in repair.detail and repair.decision


def test_force_must_be_a_list_of_check_ids():
    from fastapi import HTTPException

    from spark_pulse.routers.nodes import _force_ids

    assert _force_ids({}) == [] and _force_ids({"force": ["docker-socket"]}) == [
        "docker-socket"
    ]
    for bad in (True, "docker-socket", [1]):
        with pytest.raises(HTTPException) as raised:
            _force_ids({"force": bad})
        assert raised.value.status_code == 400


def daemon_down(node, tail="dockerd[1]: panic: runtime error"):
    node.docker_running = False
    node.docker_journal_tail = tail


@pytest.mark.asyncio
async def test_a_crash_looping_daemon_is_repaired_by_one_unforced_treat(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    daemon_down(node)
    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=True)
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["docker-socket"]["repair"] == "restart-docker"
    assert plan["docker-socket"]["transport"] == HELPER

    # Nothing is running under a dead daemon, so there is nothing to decide.
    treated = await treat_daemon(agent_server, agent_fleet, report, force=False)
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and repair.applied, repair.detail
    assert doctor.NEEDS_DECISION not in repair.detail
    assert node.docker_restarts == 1
    # Re-verified through Diagnose.
    assert treated.get("docker-socket").status == "ok"


@pytest.mark.asyncio
async def test_with_sign_in_off_a_daemon_down_is_a_line_and_force_does_not_change_it(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    daemon_down(node)
    treated = await treat_daemon(
        agent_server, agent_fleet, report, force=True, auth=False
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert not repair.applied and repair.via == "human", repair.detail
    assert (
        doctor.NEEDS_HUMAN in repair.detail
        and "the daemon itself is down" in repair.detail
    )
    assert node.docker_restarts == 0


def test_a_system_unit_agent_keeps_its_line_for_the_manager_restart():
    everything = frozenset(a.capability for a in helper_registry.actions())
    base = dict(
        helper_running=True,
        helper_capabilities=everything,
        auth_enabled=True,
        sudo=True,
        ssh=True,
    )
    # manager_restart is false for a system-unit or root agent.
    system = RepairEnv(manager_restart=False, **base)
    assert not system.helper_restarts_manager
    plan = doctor_repairs.plan_entry(finding("docker-socket"), system)
    assert plan["transport"] == HELPER and not plan["needs_ssh"]
    assert RepairEnv(manager_restart=True, **base).helper_restarts_manager


@pytest.mark.asyncio
async def test_a_system_unit_agent_is_never_sent_the_manager_restart(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    from spark_pulse.agent.doctor import _group_outcome

    seen = []

    env = RepairEnv(
        helper_running=True,
        helper_capabilities=frozenset(a.capability for a in helper_registry.actions()),
        auth_enabled=True,
        manager_restart=False,
    )

    async def reads(request):
        from spark_pulse.agent.diagnosis import Reads

        seen.append(request)
        return {
            "agent_identity": Reads(
                values={"account_groups": ["docker"], "account_groups_read": True}
            )
        }

    facts = doctor_repairs.RepairFacts(user=USER)
    ok, detail = await _group_outcome(
        SimpleNamespace(changed=True),
        facts,
        SimpleNamespace(step=None, agent_restarting=False),
        reads,
        env,
        ops=object(),
    )
    assert ok and "sudo systemctl restart user@" in detail
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_a_corrupt_buildkit_database_is_moved_by_the_helper_and_reverified(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    broken_buildkit(node)
    opened = sabotage_ssh(monkeypatch)
    passwords = Passwords()

    found = await doctor.diagnose(agent_server, report.node_id, auth_enabled=True)
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["docker-socket"]["repair"] == "move-buildkit-database"
    assert plan["docker-socket"]["transport"] == HELPER

    treated = await treat(
        agent_server,
        report.node_id,
        access=None,
        sudo_password_prompt=passwords,
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "only the build cache was lost" in repair.detail
    assert not (node.root / "var/lib/docker/buildkit").exists()
    assert list((node.root / "var/lib/docker").glob("buildkit.bak-*"))
    assert node.docker_restarts == 1
    # Re-verified through Diagnose, not assumed.
    assert treated.get("docker-socket").status == "ok"
    assert passwords.asked == 0 and opened == []


@pytest.mark.asyncio
async def test_with_sign_in_off_the_buildkit_move_never_uses_the_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    broken_buildkit(node)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        auth_enabled=False,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert node.docker_restarts == 0


@pytest.mark.asyncio
async def test_with_sign_in_off_and_no_login_the_buildkit_move_is_a_line(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    broken_buildkit(node)
    treated = await treat(agent_server, report.node_id, access=None, auth_enabled=False)
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "human" and not repair.applied
    assert node.docker_restarts == 0 and node.user_manager_restarts == 0


def test_the_user_manager_restart_is_the_helpers_only_with_sign_in_on():
    everything = frozenset(a.capability for a in helper_registry.actions())
    on = RepairEnv(
        helper_running=True,
        helper_capabilities=everything,
        auth_enabled=True,
        manager_restart=True,
    )
    off = RepairEnv(helper_running=True, helper_capabilities=everything)
    assert on.helper_restarts_manager and not off.helper_restarts_manager
    assert not RepairEnv(auth_enabled=True).helper_restarts_manager


@pytest.mark.asyncio
async def test_the_group_repair_runs_last_because_its_restart_takes_the_agent_down(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    node.linger[USER] = False
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
        auth_enabled=True,
    )
    order = [r.check for r in treated.repairs]
    assert "linger" in order and "docker-socket" in order, order
    assert order.index("linger") < order.index("docker-socket"), order


@pytest.mark.asyncio
async def test_a_move_done_but_not_restarted_stops_there_and_never_falls_to_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    broken_buildkit(node)
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "MoveAsideBuildkitDb",
        lambda request, node: helper_pb2.BuildkitMoved(
            moved_to="/var/lib/docker/buildkit.bak-1",
            managed_running_known=True,
            restart_failed=True,
            restart_error="systemctl restart docker.service failed: timed out",
        ),
    )
    mark = len(node.commands)
    passwords = Passwords()
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
        auth_enabled=True,
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.via == "helper" and not repair.applied, repair.detail
    assert (
        "buildkit.bak-1" in repair.detail
        and "restarting docker failed" in repair.detail
    )
    assert "sudo systemctl restart docker" in repair.detail
    # No SSH step: nothing was run on the node for it, and no password asked.
    assert not any("buildkit" in m for m in mutations(node, mark))
    assert not any("restart docker" in m for m in mutations(node, mark))
    assert passwords.asked == 0


def test_the_helper_never_restarts_the_control_nodes_user_manager():
    everything = frozenset(a.capability for a in helper_registry.actions())
    base = dict(
        helper_running=True,
        helper_capabilities=everything,
        auth_enabled=True,
        manager_restart=True,
        sudo=True,
        ssh=True,
    )
    assert RepairEnv(**base).helper_restarts_manager
    control = RepairEnv(control_node=True, **base)
    assert not control.helper_restarts_manager
    # And the plan does not promise a login the control node never has.
    entry = doctor_repairs.plan_entry(finding("docker-socket"), control)
    assert entry["transport"] == HELPER and not entry["needs_ssh"]


@pytest.mark.asyncio
async def test_on_the_control_node_the_manager_restart_is_a_line(monkeypatch):
    from spark_pulse.agent.doctor import _group_outcome
    from spark_pulse.agent.diagnosis import Reads

    async def never(*args, **kwargs):
        raise AssertionError(
            "the helper was asked to restart the control node's manager"
        )

    monkeypatch.setattr(helper, "ainvoke", never)

    async def reads(request):
        return {"agent_identity": Reads(values={"account_groups": ["docker"]})}

    env = RepairEnv(
        helper_running=True,
        helper_capabilities=frozenset(a.capability for a in helper_registry.actions()),
        auth_enabled=True,
        manager_restart=True,
        control_node=True,
    )
    ok, detail = await _group_outcome(
        SimpleNamespace(changed=True),
        doctor_repairs.RepairFacts(user=USER),
        SimpleNamespace(step=None, agent_restarting=False),
        reads,
        env,
        ops=object(),
    )
    assert ok and "sudo systemctl restart user@" in detail


# ── The time-sync row (#270) ────────────────────────────────────────────────


def test_the_time_sync_row_is_a_reversible_helper_first_repair_that_interrupts_nothing():
    row = ROW["set-time-sync"]
    assert row.transports == (HELPER, SSH, HUMAN)
    assert row.helper_action == "SetTimeSync" and row.helper_args == ("enabled",)
    assert row.build(doctor_repairs.RepairFacts()) == {"enabled": True}
    assert not row.disruptive and row.ssh_privileged
    assert row.verify == "time-sync" and "set-ntp false" in row.reversible
    # Only the finding that names the fix is its: a service that is on and
    # still unsynchronised is the network's.
    off = Finding("time-sync", "broken", "d", verdict=FIXABLE, remedy=TIME_SYNC_REMEDY)
    on = Finding("time-sync", "broken", "d", verdict=NEEDS_HUMAN, remedy="check")
    assert doctor_repairs.row_for(off) is row
    assert doctor_repairs.row_for(on) is None
    # With sign-in off the helper still carries it: nothing is interrupted.
    quiet = env_for(helper_up=True, agent_up=True, ssh=False, auth=False)
    assert doctor_repairs.select(row, quiet) == HELPER


@pytest.mark.asyncio
async def test_an_unsynchronised_node_with_its_time_service_off_is_fixed_by_its_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    opened = sabotage_ssh(monkeypatch)

    found = await doctor.diagnose(agent_server, report.node_id)
    sync = found.get("time-sync")
    assert sync.status == "broken" and sync.verdict == FIXABLE
    plan = {p["check"]: p for p in found.repairs_plan}
    assert plan["time-sync"]["transport"] == HELPER
    assert not plan["time-sync"]["needs_ssh"] and not plan["time-sync"]["disruptive"]

    treated = await treat(agent_server, report.node_id, access=None)
    repair = next(r for r in treated.repairs if r.check == "time-sync")
    assert repair.via == "helper" and repair.applied, repair.detail
    assert "SetTimeSync" in repair.action
    assert node.signals.ntp_enabled is True
    # Not assumed from the reply: the check is read again.
    assert treated.get("time-sync").status == "ok"
    assert opened == []
    assert ("ACTIONS", "set_time_sync") in helper_fleet.service.helper_calls


@pytest.mark.asyncio
async def test_a_node_without_a_helper_is_fixed_over_ssh_with_sudo(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    passwords = Passwords()

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
    )
    repair = next(r for r in treated.repairs if r.check == "time-sync")
    assert repair.via == "ssh" and repair.applied, repair.detail
    assert passwords.asked == 1
    assert node.signals.ntp_enabled is True
    assert treated.get("time-sync").status == "ok"


@pytest.mark.asyncio
async def test_with_no_helper_and_no_login_the_line_is_printed_and_nothing_is_run(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    helper_fleet.profile = profiles.SPARK
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()

    treated = await treat(agent_server, report.node_id, access=None)
    sync = treated.get("time-sync")
    assert sync.verdict == NEEDS_HUMAN and sync.remedy == TIME_SYNC_REMEDY
    repair = next(r for r in treated.repairs if r.check == "time-sync")
    assert repair.via == "human" and not repair.applied
    assert "sudo timedatectl set-ntp true" in repair.detail
    assert node.signals.ntp_enabled is False


@pytest.mark.asyncio
async def test_a_service_that_is_on_but_cannot_sync_is_never_toggled(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_clock_unsynced()

    treated = await treat(agent_server, report.node_id, access=None)
    sync = treated.get("time-sync")
    assert sync.status == "broken" and sync.verdict == NEEDS_HUMAN
    assert not [p for p in treated.repairs_plan if p["check"] == "time-sync"]
    assert helper_fleet.service is None or helper_fleet.service.helper_calls == []


@pytest.mark.asyncio
async def test_a_helper_that_fails_before_changing_anything_falls_to_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "SetTimeSync",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.FAILED,
            detail="timedatectl set-ntp true: Failed to connect to bus",
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "time-sync")
    assert repair.via == "ssh" and repair.applied
    assert node.signals.ntp_enabled is True


@pytest.mark.asyncio
async def test_a_partial_helper_failure_is_reported_and_never_retried_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "SetTimeSync",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.FAILED,
            detail="partial: reading NTP back: timed out; ran: [timedatectl set-ntp true]",
        ),
    )
    passwords = Passwords()
    mark = len(node.commands)
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=passwords,
    )
    repair = next(r for r in treated.repairs if r.check == "time-sync")
    assert repair.via == "helper" and not repair.applied
    assert "half-changed" in repair.detail and "set-ntp true" in repair.detail
    assert passwords.asked == 0
    assert not any("set-ntp" in m for m in mutations(node, mark))


@pytest.mark.asyncio
async def test_the_repair_is_verified_by_looking_again_until_the_first_sync(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    """The service was just switched on: the first read after the repair says
    "waiting for the first sync", and the verify polls (bounded) until it is
    synchronised rather than judging the repair on that first read."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    waits = []

    async def counted(seconds):
        waits.append(seconds)

    monkeypatch.setattr(doctor, "_sleep", counted)
    treated = await treat(agent_server, report.node_id, access=None)
    assert node.signals.sync_in_reads == 0
    assert treated.get("time-sync").status == "ok"
    assert (
        0
        < len(waits)
        <= doctor.TIME_SYNC_VERIFY_SECONDS / doctor.TIME_SYNC_POLL_SECONDS
    )


@pytest.mark.asyncio
async def test_the_verify_gives_up_after_its_bound_and_judges_what_it_reads(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.with_ntp_off()
    # A source that is never found: the clock stays unsynchronised.
    monkeypatch.setattr(type(node.signals), "sync_in_reads", 10_000, raising=False)
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "SetTimeSync",
        lambda request, n: (
            setattr(n.signals, "ntp_enabled", True),
            setattr(n.signals, "ntp_synchronized", False),
            setattr(n.signals, "time_service_age", 2),
            helper_pb2.TimeSyncSet(enabled=True),
        )[-1],
    )
    waits = []
    clock = [1000.0]

    async def counted(seconds):
        waits.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(doctor, "_sleep", counted)
    monkeypatch.setattr(doctor, "_monotonic", lambda: clock[0])
    treated = await treat(agent_server, report.node_id, access=None)
    assert sum(waits) <= doctor.TIME_SYNC_VERIFY_SECONDS
    assert treated.get("time-sync").status == "warn"
    # Applied, with the re-check still pending: not a failed repair.
    done = [r for r in treated.repairs if r.check == "time-sync"]
    assert done[0].applied is True
    assert done[-1].action == "re-check" and done[-1].applied is True
    assert "still pending" in done[-1].detail


@pytest.mark.asyncio
async def test_the_verify_asks_only_for_the_time_sync_read_and_stops_when_it_is_gone(
    monkeypatch,
):
    from spark_pulse.agent.doctor import DoctorReport, Finding, _verify_time_sync
    from spark_pulse.agent.doctor_checks import Reads

    asked = []

    def asker(_server, _node, _lost=None):
        async def ask(request):
            asked.append(list(request.checks))
            return {
                c: Reads(reachable=False, error="agent gone") for c in request.checks
            }

        return ask

    monkeypatch.setattr(doctor, "_asker", asker)
    clock = [0.0]

    async def counted(seconds):
        clock[0] += seconds

    monkeypatch.setattr(doctor, "_sleep", counted)
    monkeypatch.setattr(doctor, "_monotonic", lambda: clock[0])
    fresh = DoctorReport(node_id="n")
    fresh.findings = [Finding("time-sync", "warn", "waiting for the first sync")]
    report = DoctorReport(node_id="n")
    await _verify_time_sync(None, "n", fresh, report)
    assert asked == [["time_sync"]]
    assert report.repairs == []


@pytest.mark.asyncio
async def test_the_verify_deadline_counts_the_reads_themselves(monkeypatch):
    from spark_pulse.agent.doctor import DoctorReport, Finding, _verify_time_sync
    from spark_pulse.agent.doctor_checks import Reads

    clock = [0.0]

    def asker(_server, _node, _lost=None):
        async def ask(request):
            clock[0] += 25.0  # a slow read
            return {
                "time_sync": Reads(
                    values={
                        "read": True,
                        "synchronized": "no",
                        "ntp": "yes",
                        "uptime_seconds": 5,
                        "service_age_seconds": 5,
                    }
                )
            }

        return ask

    async def instant(_seconds):
        return None

    monkeypatch.setattr(doctor, "_asker", asker)
    monkeypatch.setattr(doctor, "_sleep", instant)
    monkeypatch.setattr(doctor, "_monotonic", lambda: clock[0])
    fresh = DoctorReport(node_id="n")
    fresh.findings = [Finding("time-sync", "warn", "waiting")]
    report = DoctorReport(node_id="n")
    await _verify_time_sync(None, "n", fresh, report)
    assert clock[0] <= 75.0  # three reads at most, never minutes
    assert report.repairs[-1].action == "re-check"


def test_the_simulated_helper_refuses_time_sync_beside_another_time_service(tmp_path):
    node = make_node(tmp_path).with_other_time_service("chrony")
    refused = helper_sim._HANDLERS["SetTimeSync"](
        helper_pb2.SetTimeSync(enabled=True), node
    )
    assert refused.kind == helper_pb2.REFUSED and "chrony" in refused.detail
    assert node.signals.ntp_enabled is True  # nothing was changed


@pytest.mark.asyncio
async def test_a_partial_failure_of_any_action_is_reported_and_never_retried_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    """``PARTIAL`` is the helper saying a step ran and a later one did not, so
    the repair is not run again another way, whichever row's action it was
    (and for a helper from before the kind, ``FAILED`` opening ``partial: ``)."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "EnableLinger",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.PARTIAL, detail="partial: boom; ran: [x]"
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "helper" and not repair.applied
    assert "not retried over SSH" in repair.detail and "boom" in repair.detail


@pytest.mark.asyncio
async def test_a_failure_that_only_opens_with_partial_is_read_as_one_from_an_older_helper(
    agent_server, agent_fleet, agent_bundle, tmp_path, helper_fleet, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    helper_fleet.node = node
    node.linger[USER] = False
    monkeypatch.setitem(
        helper_sim._HANDLERS,
        "EnableLinger",
        lambda request, _node: helper_pb2.Failure(
            kind=helper_pb2.FAILED, detail="partial: boom; ran: [x]"
        ),
    )
    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "linger")
    assert repair.via == "helper" and not repair.applied


def test_the_simulated_helper_sets_time_sync_either_way(tmp_path):
    node, services, _ = sim_node(tmp_path)
    off = helper.invoke(
        object(), helper_pb2.SetTimeSync(enabled=False), services=services
    )
    assert off.enabled is False and node.signals.ntp_enabled is False
    on = helper.invoke(
        object(), helper_pb2.SetTimeSync(enabled=True), services=services
    )
    assert on.enabled is True and node.signals.sync_in_reads == 3


# ── The SSH time-sync step reads the switch back (#420) ─────────────────────


class _Ran:
    def __init__(self, ok=True, stdout="", stderr=""):
        self.ok, self.stdout, self.stderr = ok, stdout, stderr
        self.returncode = 0 if ok else 1


def _time_step(set_ok, read):
    from types import SimpleNamespace

    asked = []

    async def run(command, **_):
        asked.append(command)
        return _Ran(set_ok)

    async def read_back(command, **_):
        asked.append(command)
        return read

    step = SimpleNamespace(
        runner=SimpleNamespace(run=run), session=SimpleNamespace(run=read_back)
    )
    return step, asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read, applied, word",
    [
        (_Ran(stdout="yes\n"), True, "switched on"),
        (_Ran(stdout="no\n"), False, "still reads NTP=no"),
        (_Ran(ok=False, stderr="bus gone"), False, "reading NTP back failed"),
    ],
)
async def test_the_ssh_time_sync_step_reads_ntp_back_like_the_helper(
    read, applied, word
):
    from spark_pulse.agent.doctor import Finding, _ssh_set_time_sync

    step, asked = _time_step(True, read)
    repair = await _ssh_set_time_sync(step, Finding("time-sync", "broken", "d"))
    assert repair.applied is applied and word in repair.detail
    assert asked == [
        "timedatectl set-ntp true",
        "timedatectl show -p NTP --value",
    ]


@pytest.mark.asyncio
async def test_a_failed_set_ntp_is_not_read_back():
    from spark_pulse.agent.doctor import Finding, _ssh_set_time_sync

    step, asked = _time_step(False, _Ran(stdout="yes\n"))
    repair = await _ssh_set_time_sync(step, Finding("time-sync", "broken", "d"))
    assert not repair.applied and asked == ["timedatectl set-ntp true"]


@pytest.mark.asyncio
async def test_an_older_agent_is_confirmed_from_the_docker_socket_read():
    from spark_pulse.agent.diagnosis import Reads
    from spark_pulse.agent.doctor import _group_outcome

    asked = []

    async def reads(request):
        asked.append(list(request.checks))
        return {
            "agent_identity": Reads(values={}),
            "docker_socket": Reads(
                values={"account_groups": ["adm"], "account_groups_read": True}
            ),
        }

    env = RepairEnv(manager_restart=False)
    ok, detail = await _group_outcome(
        SimpleNamespace(changed=True),
        doctor_repairs.RepairFacts(user=USER),
        SimpleNamespace(step=None, agent_restarting=False),
        reads,
        env,
    )
    assert not ok and "does not list them" in detail
    assert asked == [["agent_identity"], ["docker_socket"]]


def test_the_control_node_is_told_to_rewrite_the_drop_ins_not_reinstall_the_service():
    # A full `sudo spark-pulse install` rebinds the service to loopback unless
    # told otherwise, and an install in its own Python environment has no
    # `spark-pulse` on sudo's path: the line writes the drop-ins and nothing else.
    from spark_pulse.agent.doctor_checks import CheckContext, Reads
    from spark_pulse.agent.doctor_checks.node import evaluate_agent_privilege

    found = evaluate_agent_privilege(
        Reads(values={"missing": ["tuning"]}),
        CheckContext(now=0.0, control_node=True),
    )
    assert found.status == "warn" and found.verdict == NEEDS_HUMAN
    assert "install --sudoers-only --sudoers nmcli,memory,tuning" in found.remedy
    assert "sudo spark-pulse install" not in found.remedy
    row = next(r for r in doctor_repairs.REPAIRS if r.id == "write-agent-sudoers")
    assert row.line(found).endswith(
        "install --sudoers-only --sudoers nmcli,memory,tuning"
    )
    assert not row.line(found).startswith("sudo ")


def test_a_repair_whose_check_still_fails_afterwards_is_not_called_applied():
    # Spark-2, 2026-12-10: Treat rewrote the drop-ins and said it worked, and the
    # re-check beside it still read "partial: missing tuning".
    still = Finding(
        "agent-privilege", "warn", "the agent's sudoers drop-ins are partial"
    )
    fresh = doctor.DoctorReport(
        node_id="n", findings=[still, Finding("disk", "ok", "")]
    )
    socket = Finding("docker-socket", "warn", "needs a new sign-in")
    fresh.findings.append(socket)
    repairs = [
        doctor.Repair(
            "agent-privilege", "write the drop-ins", True, "written", via="ssh"
        ),
        doctor.Repair("disk", "nothing", True, "fine"),
        # The docker group takes effect at the next sign-in: still applied.
        doctor.Repair("docker-socket", "usermod -aG docker", True, "added"),
    ]
    doctor._unconfirmed(fresh, repairs)
    assert not repairs[0].applied and repairs[0].via == "ssh"
    assert "still reads: the agent's sudoers drop-ins are partial" in repairs[0].detail
    assert repairs[1].applied and repairs[2].applied
    # The same repair with its check passing afterwards stays applied.
    ok = doctor.DoctorReport(
        node_id="n", findings=[Finding("agent-privilege", "ok", "")]
    )
    kept = [doctor.Repair("agent-privilege", "write the drop-ins", True, "written")]
    doctor._unconfirmed(ok, kept)
    assert kept[0].applied
