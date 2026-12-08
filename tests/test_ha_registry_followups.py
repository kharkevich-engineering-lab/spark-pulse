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


def test_starting_a_stopped_registry_on_a_node_takes_the_recreate_path():
    service = SimpleNamespace(
        stop_container=lambda name, timeout=30: pytest.fail("start must not stop")
    )
    runner = registry.AgentRunner(SimpleNamespace(), service)
    result = runner(["docker", "start", "spark-pulse-registry"], 5)
    assert not result.ok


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
