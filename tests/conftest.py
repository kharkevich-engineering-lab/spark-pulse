"""Shared pytest setup.

Make sure the checkout the tests live in is what gets imported, even when a
`spark-pulse` editable install elsewhere in the environment points at a
different working tree.
"""

import atexit
import importlib
import shutil
import sys
import tempfile
from pathlib import Path

import os

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


#: The developer's own home, kept only to find their toolchains.
_REAL_HOME = os.path.expanduser("~")

#: A home of the suite's own, set before anything imports ``spark_pulse``.
#:
#: Two dozen paths in the product hang off ``Path.home()`` — the config
#: directory, the database, the agent's certificates, the engine index cache,
#: the Hugging Face cache — several of them at import. A developer who has also
#: run the control plane for real has all of those filled in, and a simulated
#: test that reads them fails on their machine and nowhere else (#193): the
#: real settings turned features on, the real engine index offered engines the
#: fixtures do not know, the real recipes matched names the tests look for.
#: Moving ``HOME`` catches every one of those paths at once, including any
#: added later, which routing each through config would not.
_TEST_HOME = tempfile.mkdtemp(prefix="spark-pulse-test-home-")
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)

# Toolchains live under the real home and are found through it unless told
# otherwise; the Rust interop tests build the agent with cargo.
for _var, _default in (("CARGO_HOME", ".cargo"), ("RUSTUP_HOME", ".rustup")):
    os.environ.setdefault(_var, os.path.join(_REAL_HOME, _default))
os.environ["HOME"] = _TEST_HOME
# Anything that would point back outside it. A real hub token in particular
# must never reach a simulated download, and CI has none.
for _var in (
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "HF_HOME",
    "HF_HUB_CACHE",
    "HUGGINGFACE_HUB_CACHE",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
):
    os.environ.pop(_var, None)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


#: The backend the suite runs against, read once. Empty, or a SQLite URL,
#: means "a private SQLite file per test". Anything else — a PostgreSQL URL in
#: CI — means "that server, cleaned between tests".
#:
#: Read at import and *removed from the environment*, because the per-test
#: fixture sets the variable itself. Leaving it would make the fixture
#: override the very URL an operator asked for, which is how a PostgreSQL job
#: silently runs on SQLite and reports success for a backend it never touched.
_BASE_DATABASE_URL = os.environ.pop("SPARK_PULSE_DATABASE_URL", "")
_EXTERNAL_DATABASE = bool(_BASE_DATABASE_URL) and not _BASE_DATABASE_URL.startswith(
    "sqlite"
)


@pytest.fixture(scope="session", autouse=True)
def _external_database_once():
    """Build the engine for a server backend exactly once for the whole run.

    Reconfiguring per test disposes and rebuilds the connection pool every
    time, which against PostgreSQL means thousands of pools over a run and
    connection exhaustion long before the end of it. SQLite pays nothing for
    a fresh engine — a server does.
    """
    if not _EXTERNAL_DATABASE:
        yield
        return
    from spark_pulse import db

    db.configure(_BASE_DATABASE_URL)
    db.engine()  # create the schema once
    yield
    db.dispose()


@pytest.fixture(autouse=True)
def _no_test_becomes_another_program(monkeypatch):
    """``os.exec*`` replaces the test run itself, which then never ends.

    ``spark-pulse start`` hands over to the server that way. A test that means
    to reach it patches the call; one that patches the wrong name fails here.
    """

    def refuse(*args, **kwargs):
        pytest.fail(f"a test reached os.exec*: {args!r}")

    for name in ("execv", "execve", "execvp", "execvpe"):
        monkeypatch.setattr(os, name, refuse)


@pytest.fixture(autouse=True)
def isolate_the_database(tmp_path, monkeypatch, _external_database_once):
    """A clean database per test, on whichever backend is configured.

    On SQLite that is a private file — a file rather than ``:memory:``,
    because the file path is what production uses, WAL pragmas and mode bits
    included, and a store only exercised in memory is a store whose real
    configuration nothing tests.

    On a server backend there is one database, built once, and every row is
    deleted between tests. Truncating rather than recreating is deliberate: it
    is what makes a CI run against PostgreSQL exercise the same tables,
    indexes and constraints the product will actually have.
    """
    from spark_pulse import cluster, db

    # The seal guard caches the rotation marker per database URL, and a server
    # backend keeps one URL for every test.
    cluster.forget_rotation_marker()
    if _EXTERNAL_DATABASE:
        monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", _BASE_DATABASE_URL)
        _empty_every_table(db)
        yield
        return

    url = f"sqlite:///{tmp_path / 'test.db'}"
    monkeypatch.setenv("SPARK_PULSE_DATABASE_URL", url)
    db.configure(url)
    yield
    db.dispose()


def _empty_every_table(db) -> None:
    """Delete every row, leaving the schema alone.

    Every table SQLAlchemy knows about, which is every table whose module has
    been imported — ``db.engine()`` imports them all up front for exactly this
    reason, so a store imported late in the run cannot keep its rows across
    tests and have the leak look like flakiness.
    """
    from sqlalchemy import delete as sa_delete

    # The schema is created once, by the session fixture. Creating it again
    # here raced with itself and failed on a duplicate type name; all this
    # needs to do is empty what is already there.
    with db.session_scope() as session:
        for table in reversed(db.Base.metadata.sorted_tables):
            session.execute(sa_delete(table))


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    """The per-address limiters of /auth/login and /oauth/authorize start empty."""
    from spark_pulse import auth, oauth

    auth.login_limiter.clear()
    oauth.authorize_limiter.clear()
    yield


@pytest.fixture(autouse=True)
def fresh_adopted_footprints():
    """Measurements adopted for a footprint key live in the process; each test
    starts with none."""
    from spark_pulse.tools import footprints

    footprints._adopted.clear()
    yield
    footprints._adopted.clear()


@pytest.fixture(autouse=True)
def fresh_placements():
    """No shared placement preview or claim outlives the test that made it."""
    import importlib

    importlib.import_module("spark_pulse.tools.deploy_dispatch").forget_placements()
    yield


@pytest.fixture(autouse=True)
def fresh_oidc_discovery():
    """No provider's discovery document outlives the test that fetched it.

    ``auth`` caches a document by provider URL, and tests start providers on
    ephemeral ports, which the OS hands out again: a later test whose provider
    got a port an earlier one used read that one's document, whose endpoints
    pointed at a server already shut down (``Connection refused``).
    """
    from spark_pulse import auth

    def clear():
        auth._discovery_cache.clear()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def isolate_the_leader_lease():
    """No lease and no registered loop leaks from one test into the next.

    ``app.lifespan`` registers the leader-only loops by name and installs its
    lease; a later test that acquires a lease of its own must not start the
    reconciler a previous app registered.
    """
    from spark_pulse.tools import leadership

    leadership._loops.clear()
    leadership.install(None)
    yield
    leadership.install(None)
    leadership._loops.clear()


@pytest.fixture
def held_lease():
    """A held HA lease, installed, for a test of what is fenced by it (#315).

    Built with ``ha=True`` on the test's own database and no renew thread:
    the test drives ``tick()``. Without this fixture no lease is installed and
    record writes are exactly the single-replica ones.
    """
    from spark_pulse.tools import leadership

    lease = leadership.Leadership(
        holder="host-a:1:aaaa",
        url="https://a.example",
        ha=True,
        background_gain=False,
    )
    lease.tick()
    assert lease.is_leader()
    leadership.install(lease)
    yield lease
    lease.stop()


@pytest.fixture(autouse=True)
def isolate_the_ssh_directory(tmp_path, monkeypatch):
    """Point the control plane's SSH directory at tmp_path.

    It holds the multiplexing sockets and, since bootstrap started recording
    the host key an operator confirmed, the control plane's own known_hosts.
    Without this a test that onboards a node would write a host key into the
    developer's real ``~/.config/spark-pulse/ssh``.
    """
    monkeypatch.setenv("SPARK_PULSE_SSH_CONTROL_DIR", str(tmp_path / "ssh"))


@pytest.fixture(autouse=True)
def isolate_the_legacy_import_sources(tmp_path, tmp_path_factory, monkeypatch):
    """Point every JSON migration source at tmp_path.

    Each store imports its old JSON file once, on first read. Those paths
    default to the operator's own ``~/.config/spark-pulse``, so without this a
    test would import — and a test asserting a fresh store would see — the
    real deployments, nodes and customizations of the machine running the
    suite.
    """
    # ``importlib.import_module`` by full name gets the real submodule.
    # ``from spark_pulse.tools import x`` — and ``import spark_pulse.tools.x
    # as x``, which reads the same attribute — get the *mock* under
    # SIMULATION_MODE, and the mock has no file to point anywhere. The paths
    # being isolated belong to the real modules.
    import importlib

    benchmarking = importlib.import_module("spark_pulse.tools.benchmarking")
    custom_recipes = importlib.import_module("spark_pulse.tools.custom_recipes")
    deployment_records = importlib.import_module("spark_pulse.tools.deployment_records")
    node_registry = importlib.import_module("spark_pulse.tools.node_registry")

    monkeypatch.setattr(
        deployment_records, "RECORDS_FILE", tmp_path / "deployments.json"
    )
    monkeypatch.setattr(node_registry, "_REGISTRY_PATH", tmp_path / "nodes.json")
    monkeypatch.setattr(
        custom_recipes, "_CUSTOM_PATH", tmp_path / "custom-recipes.json"
    )
    monkeypatch.setattr(benchmarking, "_BENCHMARKS_PATH", tmp_path / "benchmarks.json")
    # And its simulation twin, which writes into the tracked spark_pulse/data/
    # file: a test run used to leave its benchmarks there for the next
    # simulation backend to list.
    from filelock import FileLock

    mock_benchmarking = importlib.import_module("spark_pulse.mock.benchmarking")
    # Its own directory: several tests assert what their tmp_path holds.
    mock_file = tmp_path_factory.mktemp("mock-benchmarks") / "benchmarks.json"
    if mock_benchmarking._BENCHMARKS_PATH.exists():  # the canned history
        mock_file.write_bytes(mock_benchmarking._BENCHMARKS_PATH.read_bytes())
    monkeypatch.setattr(mock_benchmarking, "_BENCHMARKS_PATH", mock_file)
    monkeypatch.setattr(
        mock_benchmarking, "_BENCHMARKS_LOCK", FileLock(f"{mock_file}.lock")
    )
    yield
    # ~20 KB of canned history per test added up to ~70 MB of directories (#339).
    import shutil

    shutil.rmtree(mock_file.parent, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolate_managed_recipe_dirs(tmp_path, monkeypatch):
    """Keep recipe listing away from the developer's real config directory.

    ``recipe_sources`` lists the custom-recipes and OCI-recipes directories as
    first-class sources, so a developer with either of those populated would
    see their own recipes in every listing assertion.
    """
    import spark_pulse.tools.custom_files  # noqa: F401
    import spark_pulse.tools.oci_registry  # noqa: F401

    custom = sys.modules["spark_pulse.tools.custom_files"]
    oci = sys.modules["spark_pulse.tools.oci_registry"]
    monkeypatch.setattr(custom, "_CUSTOM_RECIPES_DIR", tmp_path / "_custom-recipes")
    monkeypatch.setattr(custom, "_CUSTOM_MODS_DIR", tmp_path / "_custom-mods")
    monkeypatch.setattr(oci, "RECIPES_DIR", tmp_path / "_oci-recipes")
    # The manifests a node download leaves for the verifier (#287).
    real_models = importlib.import_module("spark_pulse.tools.models")

    monkeypatch.setattr(real_models, "_MANIFEST_STORE", tmp_path / "_model-manifests")


@pytest.fixture(autouse=True)
def reset_simulated_registry():
    """Keep the process-wide simulated control-node registry per-test.

    ``spark_pulse.mock.registry`` holds one registry for the process, the way
    the real one holds one container per machine. Without this, what one test
    seeded would still be there for the next, and "the node already has it"
    would pass for the wrong reason.
    """
    from spark_pulse.mock import docker as mock_docker
    from spark_pulse.mock import registry as mock_registry

    # The simulated Docker daemon of this machine is process-wide too: a run
    # one test started (the contract test starts one) is a container a later
    # test's listing would adopt, and a standby cannot write that record.
    mock_registry.reset()
    mock_docker.reset_mock()
    yield
    mock_registry.reset()
    mock_docker.reset_mock()


@pytest.fixture(autouse=True)
def reset_simulated_node_registry():
    """Keep the process-wide simulated node registry per-test.

    ``spark_pulse.mock.node_registry`` holds one registry for the process, the
    way the real one holds one file per machine, and ``mock.discovery`` keeps
    the mDNS observations that feed the hostname-churn diagnostic. Without this
    a node one test added would still be there for the next.
    """
    from spark_pulse.mock import discovery as mock_discovery
    from spark_pulse.mock import node_registry as mock_node_registry
    from spark_pulse.mock import node_service as mock_node_service

    # The simulated peers and the containers on them go with the registry: an
    # unnamed run is placed on the node with room, which is no longer always
    # the control node, so a run one test started would otherwise be adopted
    # from a peer by a later one.
    mock_node_registry.reset()
    mock_discovery.reset_mock_discovery()
    mock_node_service.reset()
    yield
    mock_node_registry.reset()
    mock_discovery.reset_mock_discovery()
    mock_node_service.reset()


RUN_THREAD_PREFIXES = ("native-deploy-", "native-ready-", "native-ask-", "native-tidy")


def _run_threads():
    import threading

    return [
        t
        for t in threading.enumerate()
        if t.name.startswith(RUN_THREAD_PREFIXES) and t.is_alive()
    ]


@pytest.fixture(autouse=True)
def end_the_runs_a_test_left_going(
    isolate_the_database, reset_simulated_registry, reset_simulated_node_registry
):
    """End what a test left running before the state it ran in is reset.

    A run placed on the simulated peer pulls its image on a thread of its own.
    Left alone it would create its container, or publish events, in the next
    test's fresh state. It depends on the fixtures that reset that state, so it
    is torn down before them. A test that started no run pays one thread scan.
    """
    yield
    if not _run_threads():
        return
    import time

    from fastapi.testclient import TestClient

    from spark_pulse.app import create_app

    try:
        client = TestClient(create_app())
        for run in client.get("/api/deployments").json():
            client.delete(f"/api/deployments/{run['id']}")
    except Exception:  # noqa: BLE001 - the join below names what stayed
        pass
    deadline = time.monotonic() + 20
    for thread in _run_threads():
        thread.join(timeout=max(0.1, deadline - time.monotonic()))
    left = [t.name for t in _run_threads()]
    assert not left, f"the test left run threads going: {left}"


@pytest.fixture(autouse=True)
def reset_simulated_preflight():
    """Keep simulated unreachability from leaking between tests.

    ``spark_pulse.mock.preflight.UNREACHABLE`` is how a test says "this node is
    off". Left set, the next test's pre-flight reports a blocked verdict for a
    node it never touched.
    """
    from spark_pulse.mock import preflight as mock_preflight

    mock_preflight.reset()
    yield
    mock_preflight.reset()


@pytest.fixture(autouse=True)
def default_auth_disabled(monkeypatch):
    """Give every test a clean ``auth_enabled=false`` baseline on the shared
    ``config`` singleton.

    ``config._data`` is populated at import from the developer's own
    ``~/.config/spark-pulse/settings.json``. A machine set up for the dev-OIDC
    flow (``run-dev-oidc-full.sh``) has ``auth_enabled: true`` there, so
    without this every test that builds the app through the singleton would do
    so with auth on — and the startup guard now refuses to start when auth is
    on but the OIDC secret (redirected to an empty tmp secrets file in tests)
    is missing.

    Only the singleton's stored flag is reset, and only to what CI (no
    settings.json) already has. The env var is left alone, so a test that reads
    ``auth_enabled`` from YAML or the env is unaffected; a test that wants auth
    on sets it (env or ``config._data``) in its own body, overriding this; and
    the OIDC e2e suite, which drives auth through the raw env, is untouched.
    """
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "auth_enabled", False)


@pytest.fixture(autouse=True)
def isolate_the_control_planes_agent_state(tmp_path, monkeypatch):
    """Keep the CA, the enrolment ledger and this machine's identity out of
    the developer's real ``~/.config``.

    ``app.lifespan`` starts the agent transport, and the transport creates a
    certificate authority and an enrolment ledger the first time it runs. Every
    test that builds an app was creating those in the *real* config directory —
    writing a CA key into a developer's home, and then failing to enrol against
    a ledger left behind by a previous test.
    """
    import spark_pulse.app as app_module

    monkeypatch.setattr(app_module, "agent_state_dir", lambda: tmp_path / "_agent")


# ── The node agent's SSH bootstrap ──────────────────────────────────────────
#
# Used by tests/test_agent_bootstrap.py and tests/test_agent_doctor.py. They
# live here rather than in either file because both suites need all three, and
# importing a fixture by name into a module that also takes it as a parameter
# is exactly the shadowing pytest cannot see through.


@pytest.fixture
async def agent_server(tmp_path):
    """A control plane on ephemeral loopback ports, with its own CA."""
    from spark_pulse.agent import identity as ident
    from spark_pulse.agent.hub import AgentHub
    from spark_pulse.agent.server import ControlPlaneServer

    ca = ident.CertificateAuthority.load_or_create(tmp_path / "control" / "ca")
    control = ControlPlaneServer(
        ca=ca,
        directory=tmp_path / "control",
        host="127.0.0.1",
        session_port=0,
        enrollment_port=0,
        hub=AgentHub(cluster_id=ca.cluster_id, epoch=3),
    )
    await control.start()
    from spark_pulse.mock import agent_node

    agent_node.offer_trust_bundle(control)
    try:
        yield control
    finally:
        agent_node.TRUST_BUNDLES.pop(control.trust_bundle_pin, None)
        await control.stop(grace=0)


@pytest.fixture
async def agent_fleet():
    """Simulated nodes, torn down so no agent task outlives a test."""
    from spark_pulse.mock.bootstrap_node import SimulatedFleet

    fleet = SimulatedFleet()
    try:
        yield fleet
    finally:
        await fleet.shutdown()


@pytest.fixture
async def join_agent(agent_server, tmp_path):
    """Enrol stub nodes against ``agent_server`` and hold their sessions.

    These are *stubs*, not agents — see ``tests/agent_stub.py``. The agent that
    ships is one Rust binary and it is driven, as a binary, by
    ``tests/test_agent_rust_interop.py``. What these fixtures exist for is the
    other half: testing the control plane against a counterparty that can
    misbehave, which a correct agent by definition cannot.
    """
    from spark_pulse.mock import agent_node as agent_stub

    stubs: list = []

    async def _join(
        name: str,
        *,
        handler=None,
        node_id: str = "",
        connect: bool = True,
        **kwargs,
    ):
        identity = await agent_stub.enroll(
            agent_server,
            name,
            tmp_path / f"identity-{name}",
            token=agent_server.mint_token(name, node_id=node_id),
        )
        stub = agent_stub.AgentStub(
            identity,
            agent_server.session_target(),
            handler=handler or agent_stub.answer_facts,
            **kwargs,
        )
        stubs.append(stub)
        if connect:
            await stub.connect()
        return stub

    try:
        yield _join
    finally:
        for stub in stubs:
            await stub.close()


@pytest.fixture
async def agent_node(join_agent):
    """One enrolled, connected stub node."""
    return await join_agent("spark-a")


@pytest.fixture
def a_runnable_agent_binary():
    """Skip unless this machine has an agent binary it can execute.

    ``host_binary`` finds a packaged binary for this triple or a local cargo
    build, and on a runner with neither it raises. Only tests that need the
    *real* binary (to run it, or to bundle its bytes) take this fixture; the
    bundle and installer suites use ``agent_bundle``, built around a stand-in
    that never skips. Without this a missing binary was reported as a failure
    of the code under test rather than of the machine.
    """
    from spark_pulse.agent.bundle import MissingAgentBinary, host_binary

    try:
        return host_binary()
    except MissingAgentBinary as exc:
        pytest.skip(str(exc))


@pytest.fixture(scope="session")
def stand_in_agent_binary(tmp_path_factory):
    """A few KB standing for *an* agent binary where a test needs one to move
    and digest, not to run (#339).

    The real binary is 55-65 MB, and the install path unpacks it into every
    simulated node's home: a suite that did that per test wrote ~9 GB. The
    stand-in is a fixed, executable script, so its sha256 is stable and the
    bundle's digest, layout and permissions are asserted over real bytes. The
    tests that must *execute* the agent take ``a_runnable_agent_binary``.
    """
    path = tmp_path_factory.mktemp("stand-in-agent") / "spark-pulse-agent"
    path.write_bytes(b"#!/bin/sh\n# spark-pulse stand-in agent (tests)\nexit 0\n")
    path.chmod(0o755)
    return path


@pytest.fixture(scope="session")
def agent_bundle(stand_in_agent_binary):
    """The bundle the installer ships: one static binary.

    Built for *this* machine's target around a small stand-in binary
    (``stand_in_agent_binary``) rather than the 55-65 MB real one: nothing here
    executes the payload — the bundle suite asserts layout, digest and
    permissions, and the installer suite ships it to a simulated node — and
    the installer unpacks it into a node directory per test, so the real
    binary made the suite write ~9 GB of temp (#339). That the *default* target
    is the node's platform is asserted separately, in
    ``test_the_target_is_the_nodes_platform_not_the_control_planes``, and
    ``scripts/build-agent.sh`` is exercised by its own CI job.

    Session-scoped because it is content-addressed and therefore identical
    every time.
    """
    from spark_pulse.agent.bundle import build_bundle, host_target

    return build_bundle(target=host_target(), binary=stand_in_agent_binary)


@pytest.fixture(autouse=True)
def reset_agent_update_state():
    """The control plane's remembered helper state is module-level: clear it
    around every test so one case's verdict never decides another's."""
    import spark_pulse.tools.agent_update as agent_update

    agent_update.reset()
    yield
    agent_update.reset()


@pytest.fixture(autouse=True)
def agent_rendering_from_goldens(monkeypatch):
    """The agent's drop-in texts on a machine with no agent binary.

    Production reads them only from ``spark-pulse-agent render``. Where there is
    no binary to run (the PostgreSQL job has no Rust), the doctor tests are fed
    the committed golden texts instead — the files ``agent/src/render.rs`` is
    held to byte for byte by ``cargo test`` (``agent/tests/fixtures``), so the
    two cannot drift. The goldens are rendered for the user ``spark``.
    """
    import re
    from pathlib import Path

    from spark_pulse.agent import agent_render

    real = agent_render.sudoers
    fixtures = Path(__file__).resolve().parent.parent / "agent" / "tests" / "fixtures"
    #: A render that names no sudo is for the machine the test runs on, whose sudo
    #: is whatever it is (a CI runner may have sudo-rs). No test depends on that:
    #: it is rendered for a current sudo unless the test says another.
    current = "Sudo version 1.9.15p5"

    def reads_regex(line: str) -> bool:
        match = re.match(r"(?i)sudo version (\d+)\.(\d+)(?:\.(\d+))?", line.strip())
        if not match:
            return False
        major, minor, patch = (int(g or 0) for g in match.groups())
        return (major, minor, patch) >= (1, 9, 10)

    def sudoers(kind: str, user: str, *, sudo_version: str | None = None):
        version = current if sudo_version is None else sudo_version
        rendered = real(kind, user, sudo_version=version)
        if rendered is not None:
            return rendered
        golden = fixtures / f"sudoers-{kind}"
        if not golden.is_file():
            return None
        if kind == "nmcli" and not reads_regex(version):
            # The reason in the agent's words (render.rs, nmcli_sudoers), so a
            # machine with no agent binary runs the same assertions.
            line = version.strip().lower()
            why = (
                "the sudo is sudo-rs"
                if line.startswith("sudo-rs")
                else (
                    "the sudo is older than 1.9.10"
                    if line.startswith("sudo version")
                    else "could not tell the sudo version (sudo -V)"
                )
            )
            raise agent_render.NotWritable(
                f"{why}, so no nmcli sudoers rule is written"
            )
        return re.sub(r"(?m)^spark ", f"{user} ", golden.read_text())

    monkeypatch.setattr(agent_render, "sudoers", sudoers)


@pytest.fixture(autouse=True)
def _fresh_cluster_key_cache():
    """The cluster key cache is process-wide; no test inherits another's reads."""
    from spark_pulse import cluster

    cluster._cache.clear()
    cluster._warned.clear()
    import sys

    _real_registry = sys.modules.get("spark_pulse.tools.registry")
    if _real_registry is not None and hasattr(_real_registry, "_forget_host_nodes"):
        _real_registry._forget_host_nodes()
    yield
    cluster._cache.clear()
    cluster._warned.clear()


@pytest.fixture(scope="session")
def rust_agent() -> Path:
    """The agent binary, built from source (see ``tests/agent_fixtures.py``)."""
    from tests.agent_fixtures import build_rust_agent

    return build_rust_agent()


@pytest.fixture
def helper_fleet(monkeypatch):
    """The node's helper, as its agent would relay it: the simulated table.

    Both ops are patched on ``NodeOperations`` (what the doctor reaches a node
    through), so a repair travels exactly the path a real one does. Shared by
    every module that drives a repair through it; the profile and the simulated
    handlers are put back afterwards.
    """
    from types import SimpleNamespace

    from spark_pulse.agent.operations import NodeOperations
    from spark_pulse.mock import helper_sim, profiles
    from spark_pulse.mock.docker import MockDockerService
    from tests.agent_bootstrap_fixtures import HELPER_ADDRESS as address

    state = SimpleNamespace(profile=profiles.SPARK_WITH_HELPER, node=None, service=None)

    def service():
        profiles.use(address, state.profile)
        if state.node is not None:
            helper_sim.bind_node(address, state.node)
        if state.service is None:
            state.service = MockDockerService()
            state.service.address = address
        return state.service

    async def get_helper_status(self):
        return service().get_helper_status()

    async def invoke_helper(self, unit, request, timeout=None):
        return service().invoke_helper(unit, request, timeout)

    monkeypatch.setattr(NodeOperations, "get_helper_status", get_helper_status)
    monkeypatch.setattr(NodeOperations, "invoke_helper", invoke_helper)
    state.service_of = service
    # A repair driven through it never really waits: the simulated agent does
    # not drop when its user manager restarts, and no poll needs wall time.
    from spark_pulse.agent import doctor

    async def instantly(_seconds):
        return None

    monkeypatch.setattr(doctor, "AGENT_DROP_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(doctor, "_sleep", instantly)
    yield state
    profiles.reset()
    helper_sim.reset()


@pytest.fixture
def runs_take_no_memory(monkeypatch):
    """Simulated runs leave their node's free memory as it was.

    For a module that puts several large runs on one node and is about
    something else: the launch gate would wait for memory, rightly.
    """
    from spark_pulse.mock.docker import MockDockerService

    monkeypatch.setattr(MockDockerService, "_taken_by_runs", lambda self: 0)
