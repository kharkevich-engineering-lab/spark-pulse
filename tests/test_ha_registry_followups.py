"""Follow-ups from the reviews of #418, #419, #424 and #425 (#423, #421)."""

from __future__ import annotations

import importlib
import logging
from types import SimpleNamespace

import pytest

registry = importlib.import_module("spark_pulse.tools.registry")
preflight = importlib.import_module("spark_pulse.tools.preflight")

from spark_pulse import cluster, config_store  # noqa: E402
from spark_pulse import tools  # noqa: E402


@pytest.mark.asyncio
async def test_an_empty_private_key_falls_back_to_the_control_plane_key(monkeypatch):
    from spark_pulse.agent import bootstrap

    class Pair:
        private_openssh = b"control-key"

    used = {}

    class Connector:
        async def host_key(self, host, port):
            return "hk"

        async def connect(self, *a, **k):
            used["key"] = k["private_key"]
            return "session"

    monkeypatch.setattr(bootstrap, "control_plane_keypair", lambda _s: Pair())
    for empty in ("", b""):
        access = bootstrap.NodeAccess(host="h", username="u", private_key=empty)
        await bootstrap.open_node_session(None, access, connector=Connector())
        assert used["key"] == b"control-key"


@pytest.mark.asyncio
async def test_startup_refuses_when_the_shared_settings_cannot_be_warmed_in_ha(
    monkeypatch,
):
    from spark_pulse.app import create_app, lifespan
    from spark_pulse.config import HaConfigError

    def broken():
        raise RuntimeError("database is down")

    app = create_app()
    monkeypatch.setattr(config_store, "warm", broken)
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    with pytest.raises(HaConfigError, match="shared settings.*database is down"):
        async with lifespan(app):
            pass  # pragma: no cover


def test_check_ready_refuses_when_the_warm_fails_in_ha(monkeypatch):
    def broken():
        raise RuntimeError("database is down")

    monkeypatch.setattr(config_store, "warm", broken)
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    with pytest.raises(config_store.ConfigImportError, match="database is down"):
        config_store.check_ready()


def test_check_ready_wraps_a_missing_key_in_the_readiness_error(monkeypatch):
    def missing():
        raise cluster.ClusterKeyError("cannot read the cluster key /x: gone")

    monkeypatch.setattr(cluster, "ha_mode", missing)
    with pytest.raises(config_store.ConfigImportError, match="cluster key is unusable"):
        config_store.check_ready()


@pytest.fixture
def cluster_key(tmp_path, monkeypatch):
    path = cluster.generate_key_file(tmp_path / "cluster.key")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    return path


def test_a_malformed_key_logs_its_permission_warning_once(cluster_key, caplog):
    cluster_key.write_text("not a key at all\n")
    cluster_key.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(cluster.ClusterKeyError):
                cluster.cluster_key()
    warned = [r.message for r in caplog.records if "readable by" in r.message]
    assert len(warned) == 1 and "None" not in warned[0]


def test_an_oci_listing_takes_no_lock_when_nothing_is_to_be_renamed(
    monkeypatch, tmp_path
):
    from spark_pulse import library_store
    from spark_pulse.tools import oci_registry as oci

    monkeypatch.setattr(oci, "RECIPES_DIR", tmp_path)
    (tmp_path / "fine-slug.yaml").write_text("name: x\n")
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    monkeypatch.setattr(library_store, "row_paths", lambda kind: {"fine-slug.yaml"})

    def locked(*a, **k):
        raise AssertionError("the lock was taken with nothing to rename")

    monkeypatch.setattr(library_store, "syncing", locked)
    assert oci.normalize_installed_recipe_names() == []


def test_an_oci_listing_locks_when_the_rows_hold_a_non_slug_stem(monkeypatch, tmp_path):
    from spark_pulse import library_store
    from spark_pulse.tools import oci_registry as oci

    monkeypatch.setattr(oci, "RECIPES_DIR", tmp_path)
    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    monkeypatch.setattr(library_store, "row_paths", lambda kind: {"Old Stem.yaml"})
    taken = []

    class Frame:
        def __enter__(self):
            taken.append(1)

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(library_store, "syncing", lambda *k: Frame())
    oci.normalize_installed_recipe_names()
    assert taken == [1]


def test_a_docker_hub_image_is_covered_by_the_unreachable_upstream_check(monkeypatch):
    monkeypatch.setattr(preflight, "_no_registry", lambda: True)
    reach = {
        "registries": [{"host": "https://registry-1.docker.io", "state": "unreachable"}]
    }
    monkeypatch.setattr(tools.outbound, "reach_payload", lambda *a, **k: reach)
    monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
    monkeypatch.setattr(tools.node_facts, "facts_age", lambda node_id: 0.0)
    target = SimpleNamespace(id="node-b")

    assert preflight._upstream_unreachable(target, "vllm/vllm-openai:latest")
    assert preflight._upstream_unreachable(target, "docker.io/vllm/vllm-openai")
    assert preflight._upstream_unreachable(target, "ghcr.io/org/vllm") == ""


def test_the_registry_container_does_not_hold_an_image(monkeypatch):
    from spark_pulse.tools import images
    from spark_pulse.tools.labels import MODE_LABEL

    def container(name, labels):
        return SimpleNamespace(
            name=name,
            image="registry:3",
            status="running",
            labels=labels,
            metadata=SimpleNamespace(deployment="", image=""),
        )

    fake = SimpleNamespace(
        list_managed_containers=lambda *a, **k: [
            container("spark-pulse-registry", {MODE_LABEL: "registry"}),
            container("spark-pulse-skopeo", {MODE_LABEL: "registry-seed"}),
        ]
    )
    monkeypatch.setattr(tools, "docker", fake)
    monkeypatch.setattr(tools.deployment_records, "load", lambda: [])
    assert images.images_in_use() == {}


def test_a_docker_start_on_a_node_is_refused_without_touching_the_container():
    service = SimpleNamespace(
        stop_container=lambda name, timeout=30: pytest.fail("start must not remove")
    )
    runner = registry.AgentRunner(SimpleNamespace(), service)
    result = runner(["docker", "start", "spark-pulse-registry"], 5)
    assert not result.ok and result.message == registry.NO_START_ON_A_NODE


def test_a_failing_removal_on_a_node_is_a_result_and_start_looks_again(monkeypatch):
    from spark_pulse.config import config
    from tests.test_registry_placement import FakeService, _host

    monkeypatch.setattr(
        registry,
        "_host_node",
        lambda host: SimpleNamespace(
            id="node-b", address="10.0.0.2", is_control_plane=False
        ),
    )
    monkeypatch.setitem(config._data, "image_registry", {})
    _host("node-b")
    settings = registry.load_settings()
    service = FakeService()
    service.containers[settings.container_name] = "exited"
    real = service.stop_container

    def flaky(name, timeout=30):
        real(name, timeout)  # the node did remove it ...
        raise RuntimeError("agent dropped the reply")  # ... but the reply is lost

    service.stop_container = flaky
    runner = registry.AgentRunner(settings, service)
    assert not runner(["docker", "rm", "-f", settings.container_name]).ok
    state = registry.start(settings, runner)
    assert state["running"] is True


def test_ensure_running_on_a_node_recreates_a_stopped_registry(monkeypatch):
    from tests.test_registry_placement import FakeService, _host

    monkeypatch.setattr(
        registry,
        "_host_node",
        lambda host: SimpleNamespace(
            id="node-b", address="10.0.0.2", is_control_plane=False
        ),
    )
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "image_registry", {})
    _host("node-b")
    settings = registry.load_settings()
    service = FakeService()
    service.containers[settings.container_name] = "exited"
    state = registry.ensure_running(settings, registry.AgentRunner(settings, service))
    assert settings.container_name in service.removed
    assert len(service.runs) == 1 and state["running"] is True


def test_startup_with_an_unusable_key_but_no_ha_is_not_an_ha_refusal(monkeypatch):
    import asyncio

    from spark_pulse.app import create_app, lifespan

    state = {"warm_failed": False}

    def broken():
        state["warm_failed"] = True
        raise RuntimeError("x")

    def ha_mode():
        # only the question asked after the warm failed meets the bad key
        if state["warm_failed"]:
            state["warm_failed"] = False
            raise cluster.ClusterKeyError("stale key path")
        return False

    monkeypatch.setattr(config_store, "warm", broken)
    monkeypatch.setattr(config_store, "check_not_orphaned", lambda: None)
    monkeypatch.setattr(cluster, "ha_mode", ha_mode)
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)

    async def run():
        async with lifespan(create_app()):
            pass

    asyncio.run(run())  # no HaConfigError: a warning, and the app starts


def test_ha_configured_does_not_read_the_key(monkeypatch, tmp_path):
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(tmp_path / "stale.key"))
    cluster.ha_configured()  # a stale path must not raise


def test_check_ready_does_not_word_a_key_fault_as_ha_when_no_key_is_configured(
    monkeypatch,
):
    def bad():
        raise cluster.ClusterKeyError("stale")

    monkeypatch.setattr(cluster, "ha_mode", bad)
    monkeypatch.setattr(cluster, "ha_configured", lambda: False)
    with pytest.raises(config_store.ConfigImportError) as err:
        config_store.check_ready()
    assert "HA" not in str(err.value) and "cluster key is unusable" in str(err.value)
    monkeypatch.setattr(cluster, "ha_configured", lambda: True)
    with pytest.raises(config_store.ConfigImportError, match="in HA mode"):
        config_store.check_ready()


def test_a_host_node_read_before_a_commit_is_not_remembered_after_it(monkeypatch):
    """A write that commits and forgets while a read is in flight leaves that
    read's answer unremembered, and the read holds no registry lock meanwhile."""
    registry._forget_host_nodes()
    node_registry = importlib.import_module("spark_pulse.tools.node_registry")
    held = []

    def get(host):
        held.append(node_registry._MUTATION_LOCK._is_owned())
        registry._forget_host_nodes()  # a write commits and leaves, mid-read
        return SimpleNamespace(id="n", address="10.0.0.2")

    monkeypatch.setattr(tools.node_registry, "get_node", get)
    monkeypatch.setattr(tools.node_registry, "admitted_of", lambda rows: rows)
    assert registry._host_node("n") is not None  # answered, not remembered
    assert held == [False]
    assert registry._host_nodes == {}
    registry._forget_host_nodes()


def test_a_host_node_read_with_no_write_meanwhile_is_remembered(monkeypatch):
    registry._forget_host_nodes()
    monkeypatch.setattr(
        tools.node_registry, "get_node", lambda host: SimpleNamespace(id="n")
    )
    monkeypatch.setattr(tools.node_registry, "admitted_of", lambda rows: rows)
    registry._host_node("n")
    assert "n" in registry._host_nodes
    registry._forget_host_nodes()


def test_a_node_record_is_read_once_in_a_burst(monkeypatch):
    registry._forget_host_nodes()
    reads = []
    record = SimpleNamespace(id="n", address="10.0.0.2")

    monkeypatch.setattr(
        tools.node_registry, "get_node", lambda host: reads.append(host) or record
    )
    monkeypatch.setattr(tools.node_registry, "admitted_of", lambda rows: rows)
    for _ in range(5):
        assert registry._host_node("n") is record
    assert reads == ["n"]
    registry._forget_host_nodes()


def test_start_on_a_node_with_a_stopped_container_recreates_and_serves(monkeypatch):
    from tests.test_registry_placement import FakeService, _host

    nodes = {
        "node-b": SimpleNamespace(
            id="node-b", address="10.0.0.2", is_control_plane=False
        )
    }
    monkeypatch.setattr(registry, "_host_node", lambda host: nodes.get(host))
    from spark_pulse.config import config

    monkeypatch.setitem(config._data, "image_registry", {})
    _host("node-b")
    settings = registry.load_settings()
    service = FakeService()
    service.containers[settings.container_name] = "exited"
    runner = registry.AgentRunner(settings, service)

    state = registry.start(settings, runner)

    assert settings.container_name in service.removed
    assert len(service.runs) == 1 and state["running"] is True


def test_a_denied_node_stops_being_the_registry_host_at_once(monkeypatch):
    registry._forget_host_nodes()
    record = SimpleNamespace(id="n", address="10.0.0.2", state="admitted")
    admitted = {"yes": True}
    monkeypatch.setattr(tools.node_registry, "get_node", lambda host: record)
    monkeypatch.setattr(
        tools.node_registry, "admitted_of", lambda rows: rows if admitted["yes"] else []
    )
    assert registry._host_node("n") is record
    admitted["yes"] = False
    registry._forget_host_nodes()  # what leaving a registry write does
    assert registry._host_node("n") is None


def test_leaving_a_node_registry_write_forgets_the_host_node():
    node_registry = importlib.import_module("spark_pulse.tools.node_registry")

    registry._host_nodes["n"] = (10**9, object())
    with node_registry._transaction():
        pass
    assert registry._host_nodes == {}


def test_a_hub_alias_entry_with_no_host_is_skipped_and_the_canonical_name_returned(
    monkeypatch,
):
    monkeypatch.setattr(preflight, "_no_registry", lambda: True)
    reach = {
        "registries": [
            {"host": "", "state": "unreachable"},
            {"host": "https://registry.hub.docker.com/", "state": "unreachable"},
        ]
    }
    monkeypatch.setattr(tools.outbound, "reach_payload", lambda *a, **k: reach)
    monkeypatch.setattr(tools.node_facts, "facts_for", lambda node_id: None)
    monkeypatch.setattr(tools.node_facts, "facts_age", lambda node_id: 0.0)
    target = SimpleNamespace(id="node-b")
    # the node's own name for the host is shown; the canonical one only matched
    assert (
        preflight._upstream_unreachable(target, "vllm/vllm-openai")
        == "registry.hub.docker.com"
    )
    # an entry with no host alone never matches a bare (Docker Hub) image
    reach["registries"] = [{"host": "", "state": "unreachable"}]
    assert preflight._upstream_unreachable(target, "vllm/vllm-openai") == ""


def test_a_key_loosened_after_being_safe_warns_again(cluster_key, caplog):
    cluster_key.chmod(0o644)
    with caplog.at_level(logging.WARNING):
        cluster.cluster_key()
        cluster_key.chmod(0o600)
        cluster.cluster_key()
        cluster_key.chmod(0o644)
        cluster.cluster_key()
    assert sum("readable by" in r.message for r in caplog.records) == 2


def test_check_ready_lets_an_ha_config_error_through(monkeypatch):
    from spark_pulse.config import HaConfigError

    def refuse():
        raise HaConfigError("no")

    monkeypatch.setattr(cluster, "ha_mode", lambda: True)
    monkeypatch.setattr(config_store, "warm", refuse)
    with pytest.raises(HaConfigError):
        config_store.check_ready()


def test_the_rows_sweep_follows_the_collision_rule_and_a_db_error_is_no_work(
    monkeypatch,
):
    from spark_pulse import library_store
    from spark_pulse.tools import oci_registry as oci

    monkeypatch.setattr(
        library_store, "row_paths", lambda kind: {"Old Stem.yaml", "old-stem.yaml"}
    )
    assert oci._rows_rename_pending() is False

    def down(kind):
        raise RuntimeError("db down")

    monkeypatch.setattr(library_store, "row_paths", down)
    assert oci._rows_rename_pending() is False


def test_a_transport_error_on_start_on_a_node_is_followed_by_a_recreate(monkeypatch):
    from spark_pulse.config import config
    from tests.test_registry_placement import FakeService, _host

    monkeypatch.setattr(
        registry,
        "_host_node",
        lambda host: SimpleNamespace(
            id="node-b", address="10.0.0.2", is_control_plane=False
        ),
    )
    monkeypatch.setitem(config._data, "image_registry", {})
    _host("node-b")
    settings = registry.load_settings()
    service = FakeService()
    service.containers[settings.container_name] = "exited"
    inner = registry.AgentRunner(settings, service)

    def runner(argv, timeout=120):
        if argv[:2] == ["docker", "start"]:
            return registry.CommandResult(1, "", "agent connection timed out")
        return inner(argv, timeout)

    state = registry.start(settings, runner)
    assert state["running"] is True and len(service.runs) == 1


@pytest.mark.parametrize("fault", ["missing", "directory", "not-base64"])
def test_a_configured_key_with_postgres_and_an_unreadable_path_refuses_to_start(
    monkeypatch, tmp_path, fault
):
    """PostgreSQL and a key *path* is HA: a path that cannot be read stops the
    start with the reason, instead of falling back to this machine's files."""
    from spark_pulse.config import HaConfigError, assert_safe_startup

    path = tmp_path / "cluster.key"
    if fault == "directory":
        path.mkdir()
    elif fault == "not-base64":
        path.write_text("%%% not a key %%%")
    monkeypatch.setenv(cluster.CLUSTER_KEY_FILE_ENV, str(path))
    monkeypatch.setattr(cluster, "postgres_configured", lambda: True)
    with pytest.raises(HaConfigError, match="cluster key is unusable"):
        assert_safe_startup()
