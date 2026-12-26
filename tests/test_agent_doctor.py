"""The doctor: what is wrong with a node, and what can be fixed from here.

Built on the same simulated agent_fleet the installer's tests use, and on the same
probes the installer uses — which is the point. A capability measured
correctly for an install is measured correctly for a diagnosis because there
is one probe and two callers.

The three properties that matter more than coverage:

1. it is safe to run when nothing is wrong — asserted as *zero mutations*, not
   as a docstring;
2. it distinguishes "I fixed it" from "I cannot fix this from here" from "this
   needs a human on that machine", and the third is a real category;
3. the control node goes through the same function with no special case.
"""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from spark_pulse.agent.bootstrap import NodeAccess
from spark_pulse.agent.doctor import (
    BUILDKIT_INVALID_DATABASE_REMEDY,
    ENGINE_CACHE_CHECK,
    FIXABLE,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    diagnose,
    treat,
)
from spark_pulse.agent.local import start_local_agent
from spark_pulse.mock.bootstrap_node import (
    SudoPolicy,
    _split_operators,
    agent_stub_handler,
)
from spark_pulse.mock.docker import MockDockerClient, MockDockerService
from tests.agent_bootstrap_fixtures import (
    PASSWORD,
    USER,
    do_install,
    make_mac,
    make_node,
    password_prompt,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _simulated_helper(monkeypatch):
    """What a node's helper says is the host's, not this suite's: pin it to the
    simulated helper with both units running, so the doctor's helper findings
    are expected values rather than filtered ones."""
    from spark_pulse.agent.operations import NodeOperations
    from spark_pulse.mock import helper_sim, profiles
    from spark_pulse.mock.docker import MockDockerService

    profiles.reset()
    helper_sim.reset()

    # A helper that predates the repair actions (#265): it runs and reads, but
    # offers no repair, so every repair here goes the way it always did (SSH
    # with sudo, or a line). The helper's own repairs are tests/test_doctor_repairs.py.
    from dataclasses import replace

    legacy = replace(
        profiles.SPARK_WITH_HELPER,
        helper_capabilities=(
            "protocol.hello",
            "protocol.ping",
            "events.poll",
            "action.write_kernel_knobs",
        ),
    )

    async def get_helper_status(self):
        profiles.use("10.9.8.7", legacy)
        service = MockDockerService()
        service.address = "10.9.8.7"
        return service.get_helper_status()

    monkeypatch.setattr(NodeOperations, "get_helper_status", get_helper_status)
    yield
    profiles.reset()
    helper_sim.reset()


#: Every verb the doctor is allowed to use. Anything outside this set is a
#: mutation, and a diagnosis that mutates is not a diagnosis.
READ_ONLY = {
    "id",
    "printf",
    "hostname",
    "uname",
    "docker",
    "journalctl",
    "sudo",
    "loginctl",
    "systemctl",
    "command",
    "python3",
    "cat",
    "stat",
    "date",
    "df",
    "test",
    # Counting what a user does not own is a read, and the walk is bounded by
    # `head` before it is counted by `wc` — neither of which can appear as a
    # clause's first verb, so only `find` needs naming here.
    "find",
}

MUTATING_SYSTEMCTL = ("start", "stop", "restart", "enable", "disable", "daemon-reload")


def mutations(node, since: int = 0) -> list[str]:
    """Every command since ``since`` that could have changed the node.

    Split with the simulator's own quote-aware splitter rather than on ``;``:
    the reachability probe passes a python one-liner containing a semicolon,
    and a naive split would read half of it as a command nobody recognises.
    """
    found = []
    for entry in node.commands[since:]:
        for _operator, clause in _split_operators(entry["command"]):
            parts = clause.split()
            if not parts:
                continue
            if "=" in parts[0] and not parts[0].startswith("/"):
                parts = parts[1:]  # an environment prefix, not a command
            if not parts:
                continue
            verb = parts[0].rsplit("/", 1)[-1]
            if verb == "sudo":
                parts = [p for p in parts[1:] if not p.startswith("-")]
                verb = parts[0].rsplit("/", 1)[-1] if parts else ""
            if verb == "systemctl":
                rest = [p for p in parts[1:] if not p.startswith("--")]
                if rest and rest[0] in MUTATING_SYSTEMCTL:
                    found.append(clause.strip())
                continue
            if verb and verb not in READ_ONLY:
                found.append(clause.strip())
    return found


async def install(
    agent_server, agent_fleet, node, agent_bundle, *, probes=True, **kwargs
):
    """Install the agent; by default one that answers ``Diagnose``, the way
    a real agent does. ``probes=False`` is an agent that refuses it."""
    node.answers_diagnose = probes
    return await do_install(agent_server, agent_fleet, node, agent_bundle, **kwargs)


def access() -> NodeAccess:
    return NodeAccess(host="10.0.0.7", username=USER)


async def wait_disconnected(agent_server, node_id: str, timeout: float = 5.0) -> None:
    """Let the hub notice a stream that has gone.

    Stopping the unit cancels the agent's task; the control plane learns of it
    when the stream closes, which is a round trip later. Asserting before that
    would be asserting about our own timing rather than about the hub.
    """
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if not agent_server.hub.is_connected(node_id):
            return
        await asyncio.sleep(0.05)


# ── Healthy ─────────────────────────────────────────────────────────────────


async def test_a_healthy_node_reports_healthy_and_changes_nothing(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    mark = len(node.commands)

    verdict = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert verdict.healthy, [f for f in verdict.problems]
    assert [verdict.get(c).status for c in ("helper-serve", "helper-actions")] == [
        "ok",
        "ok",
    ]
    assert verdict.channels == ["agent", "ssh"]
    assert mutations(node, mark) == []
    assert verdict.repairs == []


async def test_diagnosing_twice_is_the_same_answer_and_still_no_mutation(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    first = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    mark = len(node.commands)
    second = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert [f.check for f in first.findings] == [f.check for f in second.findings]
    assert [f.status for f in first.findings] == [f.status for f in second.findings]
    assert mutations(node, mark) == []


async def test_treating_a_healthy_node_repairs_nothing(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    mark = len(node.commands)
    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert treated.healthy
    assert treated.repairs == []
    assert mutations(node, mark) == []


# ── A Mac ───────────────────────────────────────────────────────────────────


@pytest.fixture
def mac_node(monkeypatch):
    """The simulated agent runs here and reports this machine's platform."""
    from spark_pulse.agent import doctor

    monkeypatch.setattr(doctor, "_system_of", lambda server, node_id: "darwin")


async def test_a_healthy_mac_shows_no_linux_check(
    agent_server, agent_fleet, agent_bundle, tmp_path, mac_node
):
    node = make_mac(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    verdict = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert verdict.healthy, [f for f in verdict.problems]
    found = {f.check for f in verdict.findings}
    assert {"unit", "disk", "memory-pressure", "sleep", "reachability"} <= found
    linux = {"linger", "docker-socket", "agent-privilege", "swap", ENGINE_CACHE_CHECK}
    assert not found & linux
    assert not [c for c in found if c.startswith(("gpu", "fabric"))]
    assert {c for c in found if c.startswith("helper")} == {"helper-actions"}


async def test_a_mac_is_made_to_start_at_boot_and_uninstall_takes_it_back(
    agent_server,
    agent_fleet,
    agent_bundle,
    tmp_path,
    mac_node,
    monkeypatch,
    stand_in_agent_binary,
):
    from spark_pulse.agent import bootstrap
    from spark_pulse.mock import profiles
    from spark_pulse.mock.bootstrap_node import BOOT_JOB

    monkeypatch.setattr(bootstrap, "agent_binary", lambda _t: stand_in_agent_binary)
    node = make_mac(tmp_path)
    mac = replace(profiles.MAC_MINI_M6.mac, auto_login=False)
    monkeypatch.setattr(node, "profile", replace(profiles.MAC_MINI_M6, mac=mac))
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    who = {"access": access(), "connector": agent_fleet}
    found = await diagnose(agent_server, report.node_id, **who)
    assert found.get("boot").status == "warn"

    async def password(_question: str) -> str:
        return PASSWORD

    treated = await treat(
        agent_server, report.node_id, sudo_password_prompt=password, **who
    )
    assert treated.get("boot").ok, treated.repairs
    assert node.path(BOOT_JOB, "root").exists()
    await bootstrap.uninstall_agent_keep_identity(
        agent_server, access(), connector=agent_fleet, sudo_password_prompt=password
    )
    assert not node.path(BOOT_JOB, "root").exists()


async def test_a_macs_stopped_job_is_loaded_again_without_root(
    agent_server, agent_fleet, agent_bundle, tmp_path, mac_node
):
    node = make_mac(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    session = await agent_fleet.connect(node.host, USER, password=PASSWORD)
    await session.run("launchctl bootout user/1000/com.sparkpulse.agent")
    await session.close()
    await wait_disconnected(agent_server, report.node_id)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("unit").status == "broken"
    assert found.get("linger") is None
    mark = len(node.commands)
    await treat(agent_server, report.node_id, access=access(), connector=agent_fleet)
    ran = [entry["command"] for entry in node.commands[mark:]]
    assert any(c.startswith("launchctl bootstrap user/1000 ") for c in ran)
    assert not [c for c in ran if c.startswith("sudo ") and not c.endswith(" -l")]
    assert node.units["com.sparkpulse.agent"].active


# ── Faults ──────────────────────────────────────────────────────────────────


async def test_a_stopped_agent_is_found_and_restarted(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    session = await agent_fleet.connect(node.host, USER, password=PASSWORD)
    await session.run(
        "XDG_RUNTIME_DIR=/run/user/1000 systemctl --user stop "
        "spark-pulse-agent.service"
    )
    await session.close()
    await wait_disconnected(agent_server, report.node_id)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert not found.healthy
    unit = found.get("unit")
    assert unit.status == "broken"
    assert unit.verdict == FIXABLE
    assert found.get("agent-connection").status == "broken"

    fixed = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    restarted = [r for r in fixed.repairs if r.check in ("unit", "agent-connection")]
    assert restarted and all(r.applied for r in restarted)
    # Re-verified, not assumed.
    assert fixed.get("unit").status == "ok"


async def test_lingering_turned_off_is_the_it_works_until_i_log_out_fault(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.linger[USER] = False

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    linger = found.get("linger")
    assert linger.status == "broken"
    assert "log out" in linger.detail
    assert linger.verdict == FIXABLE

    fixed = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    assert node.linger[USER] is True
    assert fixed.get("linger").status == "ok"


async def test_a_docker_daemon_that_is_down_needs_a_human_on_that_machine(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Not 'no such container'. Unknown, and not repairable from here."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_running = False
    node.docker_journal_tail = (
        'dockerd[512]: level=fatal msg="failed to start daemon: error '
        'initializing graphdriver: driver not supported"'
    )
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    socket = found.get("docker-socket")
    assert socket.status == "broken", socket.detail
    assert socket.verdict == NEEDS_HUMAN
    assert "not answering" in socket.detail
    # The daemon's own last word, from `journalctl -u docker`, not just "it
    # is not answering" — that is the whole point of asking further.
    assert "graphdriver" in socket.detail
    assert "docker.service is failed" in socket.detail

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    declined = [r for r in treated.repairs if r.check == "docker-socket"]
    assert declined and not declined[0].applied
    assert NEEDS_HUMAN in declined[0].detail
    # No doomed attempt: restarting somebody's daemon is not a repair.
    assert not any("docker" in m for m in mutations(node, mark))


async def test_a_corrupt_buildkit_database_is_recognised_and_repaired(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The one docker-daemon failure specific enough to automate.

    Moving the corrupt database aside costs only the build cache — nothing a
    running container holds — which is exactly why this signature, and only
    this one, gets a `fixable-here` verdict instead of `needs-a-human`.
    """
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_running = False
    node.docker_journal_tail = (
        "dockerd[912]: failed to start daemon: error initializing buildkit: "
        "error creating buildkit instance: invalid database"
    )
    # The mock's `mv` needs something there to move, the way a real node does.
    (node.root / "var/lib/docker/buildkit").mkdir(parents=True)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    socket = found.get("docker-socket")
    assert socket.status == "broken"
    assert socket.verdict == FIXABLE
    assert socket.remedy == BUILDKIT_INVALID_DATABASE_REMEDY
    assert "invalid database" in socket.detail

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.applied
    assert "only the build cache was lost" in repair.detail
    # Re-verified, not assumed: the daemon actually answers now.
    assert treated.get("docker-socket").status == "ok"
    assert node.docker_running is True
    assert not (node.root / "var/lib/docker/buildkit").exists()


async def test_a_docker_daemon_down_for_an_unrecognised_reason_stays_a_human_problem(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The automated repair is guarded to exactly the buildkit signature."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_running = False
    node.docker_journal_tail = "dockerd[1]: panic: runtime error"

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    socket = found.get("docker-socket")
    assert socket.verdict == NEEDS_HUMAN
    assert socket.remedy != BUILDKIT_INVALID_DATABASE_REMEDY
    assert "panic: runtime error" in socket.detail


async def test_a_journal_permission_denial_degrades_gracefully(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """A node where the login user cannot read the journal is not a crash —
    the doctor's other findings still stand, and this one says why it does
    not know more."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_running = False
    node.docker_journal_denied = True
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    socket = found.get("docker-socket")
    assert socket.status == "broken"
    assert socket.verdict == NEEDS_HUMAN
    assert "could not read the docker journal" in socket.detail
    # Every other check still ran; a permission denial on one line is not a
    # failure of the whole diagnosis.
    assert found.get("disk") is not None
    assert found.get("disk").status != "unknown"
    assert not any("docker" in m for m in mutations(node, mark))


async def test_a_user_no_longer_in_docker_is_added_and_the_group_applied(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_socket_users.discard(USER)
    node.users[USER].groups = ("adm", "sudo")
    restarts_before = node.user_manager_restarts

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    socket = found.get("docker-socket")
    assert socket.status == "broken"
    assert socket.verdict == FIXABLE

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == "docker-socket")
    assert repair.applied
    # The group is not only added; the user manager is restarted so it takes
    # effect, and the repair says so rather than sending someone to re-login.
    assert "run containers now" in repair.detail
    assert "docker" in node.users[USER].groups
    assert node.user_manager_restarts == restarts_before + 1


async def test_an_expired_certificate_is_a_decision_not_a_repair(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    entry = agent_server.ledger.get(report.node_id)
    entry.cert_not_after = time.time() - 3600
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    certificate = found.get("certificate")
    assert certificate.status == "broken"
    assert certificate.verdict == NEEDS_DECISION
    assert "re-enrol" in certificate.remedy

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    declined = next(r for r in treated.repairs if r.check == "certificate")
    assert not declined.applied
    # Nothing was destroyed to "fix" it.
    assert node.exists(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    assert mutations(node, mark) == []


async def test_a_certificate_close_to_expiry_is_repaired_by_a_restart(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    entry = agent_server.ledger.get(report.node_id)
    entry.cert_not_after = time.time() + 3600

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("certificate").status == "warn"
    assert found.get("certificate").verdict == FIXABLE

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    repair = next(r for r in treated.repairs if r.check == "certificate")
    assert repair.applied
    assert "restart" in repair.action


async def test_clock_skew_is_named_and_not_corrected(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.clock_skew = 3600
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    clock = found.get("clock")
    assert clock.status == "broken"
    assert clock.verdict == NEEDS_HUMAN
    assert "backdated five minutes" in clock.detail

    await treat(agent_server, report.node_id, access=access(), connector=agent_fleet)
    assert mutations(node, mark) == []


async def test_an_agent_behind_the_control_plane_is_reported_as_an_install(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    monkeypatch.setattr("spark_pulse.agent.doctor.__version__", "99.0.0")

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    version = found.get("agent-version")
    assert version.status == "warn"
    assert "99.0.0" in version.detail
    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    repair = next(r for r in treated.repairs if r.check == "agent-version")
    assert not repair.applied
    assert "keeps the identity" in repair.detail


async def test_a_rotated_ca_is_a_decision_because_the_pin_exists_to_refuse_it(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    identity_path = node.path(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    import json

    data = json.loads(identity_path.read_text())
    data["trust_bundle_pin"] = "a-pin-from-a-CA-that-is-gone"
    identity_path.write_text(json.dumps(data))

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    bundle_finding = found.get("trust-bundle")
    assert bundle_finding.status == "broken"
    assert bundle_finding.verdict == NEEDS_DECISION


async def test_a_truncated_ca_file_with_a_matching_pin_is_re_pushed(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    ca = node.path(f"/home/{USER}/.local/share/spark-pulse/agent-identity/ca.pem", USER)
    ca.write_text("-----BEGIN CERTIFICATE-----\ntruncated\n")

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("trust-bundle").status == "ok"
    assert found.get("trust-bundle-file").status == "warn"

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert ca.read_bytes() == agent_server.trust_bundle_pem
    assert treated.get("trust-bundle-file").status == "ok"


async def test_a_loose_private_key_mode_is_tightened(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    key = node.path(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/node.key", USER
    )
    key.chmod(0o644)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.get("identity-permissions").status == "warn"

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert key.stat().st_mode & 0o777 == 0o600
    assert treated.get("identity-permissions").status == "ok"


async def test_a_node_that_cannot_reach_the_control_plane_says_so(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.can_reach_control_plane = False

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    reach = found.get("reachability")
    assert reach.status == "broken"
    assert reach.verdict == NEEDS_HUMAN


async def test_a_full_disk_is_a_human_problem(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.free_bytes = 1024**3

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    disk = found.get("disk")
    assert disk.status == "warn"
    assert disk.verdict == NEEDS_HUMAN
    assert "does not delete anybody's data" in disk.remedy


async def test_a_partial_identity_directory_is_refused_not_repaired(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    identity_path = node.path(
        f"/home/{USER}/.local/share/spark-pulse/agent-identity/identity.json", USER
    )
    identity_path.write_text("{not json at all")

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    identity = found.get("identity")
    assert identity.status == "broken"
    assert identity.verdict == NEEDS_DECISION
    assert "half an identity" in identity.detail


# ── The engine caches, and who owns them ────────────────────────────────────


def cache_dirs():
    """The directories a deploy binds, as the doctor asks the node about them."""
    from spark_pulse.tools.native_runtime import engine_cache_dirs

    return engine_cache_dirs()


def make_caches(node, user=USER):
    """Create every engine cache directory on the node.

    A directory that is not there is not a fault — the check skips it — so
    "clean" has to mean present and owned rather than absent.
    """
    for directory in cache_dirs():
        node.path(directory, user).mkdir(parents=True, exist_ok=True)


async def test_a_node_whose_caches_are_its_operators_is_clean(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    make_caches(node)
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    caches = found.get(ENGINE_CACHE_CHECK)
    assert caches.status == "ok"
    assert caches.channel == "agent"
    assert USER in caches.detail
    assert found.healthy
    assert mutations(node, mark) == []


async def test_root_owned_engine_caches_are_named_and_given_back(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The upgrade blocker 1.28.2 left behind, as it is on a real Spark.

    Engines ran as root until 1.28.2 and run as the operator now, so a cache
    written by the old ones is unreadable to the new ones and the deploy dies
    on a temp file whose name says nothing. The counts here are the ones
    measured on the control node of a two-node cluster.
    """
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    make_caches(node)
    node.foreign_owned.update({"~/.cache/vllm": 17980, "~/.triton": 2510})

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    caches = found.get(ENGINE_CACHE_CHECK)
    assert caches.status == "broken"
    assert caches.verdict == FIXABLE
    assert caches.remedy == "run: sudo chown -R $USER ~/.cache/vllm ~/.triton"
    assert "~/.cache/vllm" in caches.detail and "~/.triton" in caches.detail
    # Bounded, and it says so rather than claiming a count it stopped short of.
    assert "10000+ entries" in caches.detail
    assert "2510 entries" in caches.detail
    # The cause, not just the symptom: an operator reading this knows why now.
    assert "ran as root before 1.28.2" in caches.detail

    treated = await treat(
        agent_server,
        report.node_id,
        access=access(),
        connector=agent_fleet,
        sudo_password_prompt=password_prompt(PASSWORD),
    )
    repair = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert repair.applied, repair.detail
    assert "chown -hR alex:alex" in repair.action
    # Exactly the two that were foreign, not every cache the engine binds.
    assert '"$HOME/.cache/vllm"' in repair.action
    assert '"$HOME/.triton"' in repair.action
    assert "flashinfer" not in repair.action
    assert node.foreign_owned == {}
    # Re-verified on the node, not assumed from a zero exit code.
    assert treated.get(ENGINE_CACHE_CHECK).status == "ok"


async def test_without_sudo_the_cache_fault_is_a_line_to_run_on_that_machine(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """No sudo path, so no repair from here — and the remedy is runnable."""
    node = make_node(tmp_path, sudo=SudoPolicy(mode="none"))
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    make_caches(node)
    node.foreign_owned.update({"~/.cache/flashinfer": 506})
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    caches = found.get(ENGINE_CACHE_CHECK)
    assert caches.status == "broken"
    assert caches.verdict == NEEDS_HUMAN
    assert caches.remedy == "run: sudo chown -R $USER ~/.cache/flashinfer"

    treated = await treat(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    declined = next(r for r in treated.repairs if r.check == ENGINE_CACHE_CHECK)
    assert not declined.applied
    assert NEEDS_HUMAN in declined.detail
    assert node.foreign_owned == {"~/.cache/flashinfer": 506}
    assert not any("chown" in m for m in mutations(node, mark))


async def test_the_control_nodes_caches_are_read_over_its_own_agent(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """No SSH at all — the shape the control node is diagnosed in.

    It is the machine the 17,980 root-owned entries were found on, and it is
    the one the doctor never treats over SSH, so the check has to reach it
    some other way: `Diagnose`, unprivileged, and the verdict is the
    `chown` line to run there.
    """
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    make_caches(node)
    node.foreign_owned.update({"~/.cache/huggingface": 12})
    stub = node.agent_runner.agent_for(node.host)
    stub.handler = agent_stub_handler(node, USER)

    found = await diagnose(agent_server, report.node_id)
    caches = found.get(ENGINE_CACHE_CHECK)
    assert caches.channel == "agent"
    assert caches.status == "broken"
    assert caches.verdict == NEEDS_HUMAN
    assert caches.remedy == "run: sudo chown -R $USER ~/.cache/huggingface"
    assert "12 entries" in caches.detail


async def test_an_agent_that_cannot_run_the_probe_is_unknown_not_clean(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The default stub refuses the probe, and unknown is not idle."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)

    found = await diagnose(agent_server, report.node_id)
    caches = found.get(ENGINE_CACHE_CHECK)
    assert caches.status == "unknown"
    assert "could not run the check" in caches.detail
    assert found.healthy, "unknown is not a fault"


# ── Channels ────────────────────────────────────────────────────────────────


async def test_the_doctor_works_over_ssh_when_the_agent_is_unreachable(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """The case the doctor exists for: the agent channel is gone."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.kill_agent()
    await wait_disconnected(agent_server, report.node_id)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert "ssh" in found.channels
    assert "agent" not in found.channels
    # SSH still answers what only it can: the agent service's own state and
    # the identity files. What the agent alone reads is unknown, never read
    # over the login.
    assert found.get("linger").status == "ok"
    assert found.get("unit").channel == "ssh"
    assert found.get("identity").status == "ok"
    assert found.get("docker-socket").status == "unknown"
    assert found.get("disk").status == "unknown"
    assert found.get("agent-connection").status == "broken"


async def test_without_ssh_only_the_control_plane_and_agent_checks_run(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    found = await diagnose(agent_server, report.node_id)
    assert found.channels == ["agent"]
    assert found.get("agent-connection").status == "ok"
    # No SSH was offered and nothing here needed it: the host reads went
    # through the agent. Only the genuinely SSH-only checks are unknown.
    for check in ("unit", "linger", "docker-socket", "disk", "clock"):
        moved = found.get(check)
        assert moved.status == "ok", (check, moved)
        assert moved.channel == "agent"
        assert moved.category and moved.tier == "light"
    for check in ("identity", "reachability"):
        assert found.get(check).status == "unknown"
        assert found.get(check).channel == "ssh"
    assert found.healthy  # unknown is not a fault


async def test_an_agent_that_fails_the_host_reads_is_unknown_with_the_reason(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """Unknown is not zero: no answer is never ``ok``."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    found = await diagnose(agent_server, report.node_id)
    for check in ("unit", "linger", "docker-socket", "disk", "clock"):
        finding = found.get(check)
        assert finding.status == "unknown", check
        assert "could not run the check" in finding.detail
        assert finding.channel == "agent"


async def test_an_agent_that_did_not_answer_is_read_over_ssh_only_for_its_own_service(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """A pre-op agent ("command carries no op") must not hide the agent
    service's own state, which a login can say; every other check is unknown and
    nothing is read by logging in for it."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    mark = len(node.commands)

    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert found.channels == ["agent", "ssh"]
    for check in ("unit", "linger"):
        finding = found.get(check)
        assert finding.status == "ok", (check, finding)
        assert finding.channel == "ssh"
    for check in ("docker-socket", "disk", "clock"):
        finding = found.get(check)
        assert finding.status == "unknown", (check, finding)
        assert finding.channel == "agent"
    assert len([f for f in found.findings if f.check == "disk"]) == 1
    asked = " ".join(c["command"] for c in node.commands[mark:])
    assert "df -" not in asked and "date +%s" not in asked


async def test_one_read_that_timed_out_marks_only_its_own_check_unknown(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    answer = agent_stub_handler(node, USER)

    def handler(command):
        result = answer(command)
        if command.WhichOneof("op") == "diagnose":
            for finding in result.diagnosis.findings:
                if finding.check == "docker_socket":
                    finding.status = "unknown"
                    finding.reason_code = "timeout"
                    del finding.readings[:]
        return result

    node.agent_runner.agent_for(node.host).handler = handler
    found = await diagnose(agent_server, report.node_id)
    socket = found.get("docker-socket")
    assert socket.status == "unknown"
    assert "took too long" in socket.detail
    assert found.get("disk").status == "ok"
    assert found.get("clock").status == "ok"
    assert found.get("unit").status == "ok"


async def test_a_silent_agent_costs_one_wait_not_one_per_command(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent.operations import NodeOperations

    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    asked = []
    diagnoses = []

    async def silent_check(self, request):
        asked.append(request)
        raise TimeoutError("no answer from the agent")

    async def silent_diagnose(self, request, timeout=None):
        diagnoses.append(request)
        raise TimeoutError("no answer from the agent")

    monkeypatch.setattr(NodeOperations, "diagnose", silent_diagnose)
    monkeypatch.setattr(NodeOperations, "check_node", silent_check)
    found = await diagnose(agent_server, report.node_id)
    # The runtime check is a typed op of its own. Its silence is the one wait
    # for the node: the catalogue is spared (one guard for both).
    assert len(asked) == 1
    assert len(diagnoses) == 0
    for check in ("unit", "linger", "docker-socket", "disk", "clock"):
        assert found.get(check).status == "unknown", check


async def test_a_docker_group_added_after_the_agent_started_says_so(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.docker_socket_users.discard(USER)
    node.agent_groups = ("adm", "sudo")  # the account has docker; the agent not
    found = await diagnose(agent_server, report.node_id)
    socket = found.get("docker-socket")
    assert socket.status == "broken"
    assert "agent has not been restarted" in socket.detail
    assert "systemctl restart user@" in socket.remedy
    # No SSH was offered and the helper offers no repair: nothing here can act,
    # so it is a line for a person, not a promise (#264).
    assert socket.verdict == NEEDS_HUMAN
    with_login = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert with_login.get("docker-socket").verdict == FIXABLE


async def test_the_to_dict_keeps_its_keys_and_gains_category_and_tier(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    data = (await diagnose(agent_server, report.node_id)).to_dict()
    row = next(f for f in data["findings"] if f["check"] == "disk")
    assert {
        "check",
        "status",
        "detail",
        "channel",
        "verdict",
        "remedy",
        "tuning",
    } <= set(row)
    assert (row["category"], row["tier"]) == ("host", "light")


async def test_the_control_node_is_diagnosed_by_the_same_function(
    agent_server, tmp_path, a_runnable_agent_binary, monkeypatch
):
    """No special case. The control node's own agent, through ``diagnose``.

    The agent is real, so the host it reads is this machine; the disk is the one
    reading a test must not take from it, so ``df`` is answered with a fixed
    healthy value and every other command goes through to the real agent.
    """

    local = await start_local_agent(
        agent_server,
        directory=tmp_path / "local-agent",
        docker_service=MockDockerService(MockDockerClient()),
        host="127.0.0.1",
        wait=10.0,
    )
    from spark_pulse import tools

    me = before = None
    try:
        # The simulated registry records a fabric for the control node; this
        # machine's real agent has no ConnectX card, so the record is made to
        # say what the agent says (and put back afterwards).
        me = tools.node_registry.self_node()
        assert me is not None, "the simulated registry has no control-plane node"
        before = {
            "ethernet_interface": me.ethernet_interface,
            "infiniband_interfaces": me.infiniband_interfaces,
            "fabric_addresses": me.fabric_addresses,
        }
        tools.node_registry.update_node(
            me.id,
            ethernet_interface="",
            infiniband_interfaces=(),
            fabric_addresses=(),
        )
        found = await diagnose(agent_server, local.node_id)
        assert found.channels == ["agent"]
        assert found.get("agent-connection").status == "ok"
        assert found.get("membership").status == "ok"
        # It is never logged into, so what only a login reads is not a check it
        # has: "unknown" would stand there for good.
        from spark_pulse.agent.doctor import SSH_ONLY

        assert not {f.check for f in found.findings} & set(SSH_ONLY)
        # The runtime is whatever this machine runs — Docker on CI, rootless
        # Podman on a desktop — and the run backend checked it through the
        # agent. Its health is the host's, not this test's (#168).
        daemon = {
            "docker": "docker-daemon",
            "podman": "podman-daemon",
            "unknown": "container-runtime",
        }[found.runtime]
        assert found.get(daemon).channel == "agent"
        assert found.get("gpu-access").channel == "agent"
        disk = found.get("disk")
        assert (disk.status, disk.channel) == ("ok", "agent")
        others = [
            f
            for f in found.problems
            if f.check
            not in (
                daemon,
                "gpu-access",
                "podman-socket",
                "subuid",
                # What drop-ins the machine running the tests holds is the
                # host's, not this test's (#266).
                "agent-privilege",
                # Read for real from this machine by its own agent: its disk,
                # its clock and who owns its caches are the host's.
                "disk",
                "clock",
                "engine-cache-ownership",
            )
            # The agent is real and reads this machine's own fabric: a CI
            # runner with a 100 Gb/s mlx5 NIC is not a Spark, and what it
            # reports is the host's, not this test's.
            and f.category != "fabric"
        ]
        assert not others, others
        # Pinned, not filtered: the helper read is the simulated one below.
        assert found.get("helper-serve").status == "ok"
        assert found.get("helper-actions").status == "ok"
    finally:
        if me is not None:
            tools.node_registry.update_node(me.id, **before)
        await local.stop()


async def test_a_node_the_ledger_has_never_heard_of_is_a_decision(agent_server):
    found = await diagnose(agent_server, "00000000-0000-4000-8000-000000000000")
    membership = found.get("membership")
    assert membership.status == "broken"
    assert membership.verdict == NEEDS_DECISION


async def test_ssh_unreachable_degrades_to_the_agent_channel(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    """SSH is the recovery channel; when it is down too, the doctor reports
    the host checks as unknown rather than raising — the agent-channel checks
    still stand."""
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    # An address the fleet cannot reach: diagnose must not raise.
    found = await diagnose(
        agent_server,
        report.node_id,
        access=NodeAccess(host="10.255.255.1", username=USER),
        connector=agent_fleet,
    )
    assert found.get("membership").status == "ok", "the agent channel answered"
    # The host reads the agent answers did not need the login.
    assert found.get("unit").status == "ok"
    identity = found.get("identity")
    assert identity.status == "unknown"
    assert "could not reach" in identity.detail
    assert "ssh" not in found.channels, "ssh was not actually established"


# ── Agent-only checks never go to SSH (#269) ───────────────────────────────


def _fabric_record():
    from spark_pulse.agent.doctor_checks import FabricRecord

    return FabricRecord(
        "enp1s0f0np0", ("rocep1s0f0",), ("192.168.100.11",), ("192.168.100.12",)
    )


def _fabric_findings(report):
    return [f for f in report.findings if f.check.startswith("fabric-")]


async def test_an_old_agent_leaves_fabric_checks_unknown_once_and_never_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor as doctor_module

    monkeypatch.setattr(
        doctor_module, "fabric_record_for", lambda *a, **k: _fabric_record()
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    for check in ("fabric-ports", "fabric-mtu", "fabric-errors", "fabric-registry"):
        mine = [f for f in found.findings if f.check == check]
        assert len(mine) == 1, check
        assert (mine[0].status, mine[0].channel) == ("unknown", "agent")
    assert len([f for f in found.findings if f.check == "versions"]) == 1
    asked = " ".join(c["command"] for c in node.commands)
    assert "infiniband" not in asked and "ping" not in asked


async def test_a_node_with_no_fabric_record_reports_no_fabric_check_even_unreachable(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert _fabric_findings(found) == []


async def test_with_the_agent_down_no_fabric_check_is_read_over_ssh(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor as doctor_module

    monkeypatch.setattr(
        doctor_module, "fabric_record_for", lambda *a, **k: _fabric_record()
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    node.kill_agent()
    await wait_disconnected(agent_server, report.node_id)
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    # The agent is down and SSH works: what only the agent reads is unknown,
    # once, and nothing tries to read it over the login.
    for check in ("fabric-ports", "fabric-mtu", "fabric-errors", "fabric-registry"):
        mine = [f for f in found.findings if f.check == check]
        assert len(mine) == 1, check
        assert (mine[0].status, mine[0].detail) == (
            "unknown",
            "the agent did not answer",
        )
    assert [f.status for f in found.findings if f.check == "versions"] == ["unknown"]
    assert len([f for f in found.findings if f.check == "disk"]) == 1
    asked = " ".join(c["command"] for c in node.commands)
    assert "infiniband" not in asked and "ping" not in asked


async def _unknown_once(found):
    for check in ("fabric-ports", "fabric-mtu", "fabric-errors", "fabric-registry"):
        mine = [f for f in found.findings if f.check == check]
        assert len(mine) == 1, check
        assert (mine[0].status, mine[0].channel) == ("unknown", "agent")
    assert len([f for f in found.findings if f.check == "versions"]) == 1


async def test_unanswered_checks_are_unknown_when_no_ssh_was_offered(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor as doctor_module

    monkeypatch.setattr(
        doctor_module, "fabric_record_for", lambda *a, **k: _fabric_record()
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    await _unknown_once(await diagnose(agent_server, report.node_id))


async def test_unanswered_checks_are_unknown_when_the_ssh_login_failed(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor as doctor_module

    monkeypatch.setattr(
        doctor_module, "fabric_record_for", lambda *a, **k: _fabric_record()
    )
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    agent_fleet.fail_hosts.add(node.host)
    found = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert "ssh" not in found.channels
    await _unknown_once(found)


async def test_a_not_applicable_check_is_not_unknown_on_any_exit(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle, probes=False)
    assert _fabric_findings(await diagnose(agent_server, report.node_id)) == []
    agent_fleet.fail_hosts.add(node.host)
    failed = await diagnose(
        agent_server, report.node_id, access=access(), connector=agent_fleet
    )
    assert _fabric_findings(failed) == []


async def test_a_registry_failure_makes_the_fabric_checks_unknown_not_absent(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor as doctor_module

    def broken(*a, **k):
        raise RuntimeError("the registry is locked")

    monkeypatch.setattr(doctor_module, "fabric_record_for", broken)
    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    found = await diagnose(agent_server, report.node_id)
    mine = _fabric_findings(found)
    assert {f.check for f in mine} == {
        "fabric-ports",
        "fabric-mtu",
        "fabric-errors",
        "fabric-registry",
        "fabric-peer",
    }
    for finding in mine:
        assert finding.status == "unknown"
        assert (
            "could not read the fabric record: the registry is locked" in finding.detail
        )
    assert len(mine) == len({f.check for f in mine})


async def test_an_agent_too_old_for_diagnose_says_so_at_the_top_of_the_report(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent.operations import NodeOperations

    node = make_node(tmp_path)
    report = await install(agent_server, agent_fleet, node, agent_bundle)

    async def old(self, request, timeout=None):
        raise RuntimeError("command carries no op")

    monkeypatch.setattr(NodeOperations, "diagnose", old)
    found = await diagnose(agent_server, report.node_id)
    top = next(f for f in found.findings if f.check == "agent-version")
    assert top.status == "warn"
    assert top.detail.startswith("update the agent on ")
    assert report.node_id in top.remedy and "/update" in top.remedy
    assert [f.check for f in found.findings].count("agent-version") == 1
    for check in ("docker-socket", "disk", "clock"):
        assert found.get(check).status == "unknown"
        assert "update the agent" in found.get(check).detail


@pytest.mark.asyncio
async def test_the_control_nodes_outdated_agent_is_told_to_upgrade_the_package():
    from spark_pulse.agent import doctor
    from spark_pulse.agent.local import CONTROL_NODE_NAME

    report = doctor.DoctorReport(node_id="local")
    reads = {"clock": doctor.Reads(reachable=False, error="update the agent")}
    entry = type("Entry", (), {"name": CONTROL_NODE_NAME})()
    doctor._explain_outdated(report, reads, "local", entry)
    top = report.findings[0]
    assert top.check == "agent-version"
    assert "upgrade the spark-pulse package" in top.remedy
    assert "/update" not in top.remedy


def test_the_boot_time_comes_from_an_uptime_a_read_carried():
    import time

    from spark_pulse.agent.diagnosis import Reads
    from spark_pulse.agent.doctor import _booted_at

    now = time.time()
    found = _booted_at(
        {
            "disk": Reads(values={}),
            "time_sync": Reads(values={"uptime_seconds": 600}),
        }
    )
    assert found is not None and abs(found - (now - 600)) < 5
    assert _booted_at({"kernel": Reads(reachable=False)}) is None
    assert _booted_at({"kernel": Reads(values={"uptime_seconds": True})}) is None
