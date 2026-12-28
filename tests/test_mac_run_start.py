"""A run on a Mac is planned and started (#524, #525)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse import tools
from spark_pulse.agent.errors import NodeOperationError
from spark_pulse.mock import profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools.backends.docker import lifecycle, planning, state
from spark_pulse.tools.backends.native import launch

MAC = "10.9.0.7"
ENGINES = "/Users/spark/Library/Caches/spark-pulse/engines/"
RECIPE = {
    "id": "tiny",
    "name": "Tiny",
    "recipe_version": "2",
    "model": "org/Tiny-GGUF",
    "engine": "llama-cpp",
    "engines": {"llama-cpp": {"args": "--ctx-size 512", "env": {"K": "v"}}},
    "defaults": {"port": 8080},
}


@pytest.fixture
def mac(monkeypatch):
    real = profiles.profile_for
    monkeypatch.setattr(
        profiles,
        "profile_for",
        lambda address: profiles.MAC_MINI_M6 if address == MAC else real(address),
    )
    node = tools.node_registry.add_node(name="mini", address=MAC)
    known = tools.node_facts.facts_for
    monkeypatch.setattr(
        tools.node_facts,
        "facts_for",
        lambda node_id: (
            SimpleNamespace(platform="darwin/arm64")
            if node_id == node.id
            else known(node_id)
        ),
    )
    service = MockDockerService()
    service.address = MAC
    monkeypatch.setattr(
        tools.node_service.NodeServices,
        "for_address",
        lambda self, address, **_kw: service,
    )
    recipe = tools.recipes.get_recipe
    monkeypatch.setattr(
        tools.recipes, "get_recipe", lambda i: RECIPE if i == "tiny" else recipe(i)
    )
    monkeypatch.setattr(lifecycle, "probe_ready", lambda *_a, **_kw: True)
    return service


def _plan():
    return planning.plan("tiny", nodes=[MAC], solo=False, allow_missing_model=True)


def test_the_plan_is_of_a_job_and_not_of_a_container(mac):
    plan = _plan()
    assert plan.backend == "launchd"
    assert plan.image_ref.startswith("https://") and "#sha256=" in plan.image_ref
    assert plan.image_present is False
    assert plan.image_size_bytes == plan.artifact["size"]
    assert any("downloaded before the run starts" in w for w in plan.warnings)
    assert plan.container.mounts == {} and plan.cache_mounts == []
    # Nothing names a container's paths.
    assert "/home/spark" not in str(plan.to_dict())
    assert plan.container.env["LLAMA_CACHE"] == "~/.cache/llama.cpp"
    assert plan.container.env["K"] == "v"


def test_a_recipes_loras_are_not_promised_on_a_mac(mac, monkeypatch):
    lora = {"name": "ink", "repo": "org/ink", "file": "ink.safetensors"}
    monkeypatch.setitem(RECIPE, "loras", [{**lora, "path": "/loras/ink"}])
    plan = _plan()
    assert plan.loras == []
    assert "this recipe's LoRAs are not available on a Mac" in plan.warnings


def test_a_start_fetches_the_engine_and_runs_it(mac):
    plan = _plan()
    record = lifecycle.start(plan, wait=True)
    assert record["status"] == "running", record.get("error_message")
    (run,) = mac.native_runs.values()
    assert run["argv"][0].startswith(ENGINES)
    assert run["argv"][0].endswith("/llama-server")
    assert "llama-server" not in run["argv"][1:]
    assert run["argv"][run["argv"].index("--port") + 1] == str(plan.port)
    assert run["env"]["LLAMA_CACHE"] == "/Users/spark/.cache/llama.cpp"
    assert run["labels"]["spark-pulse.deployment"] == plan.deployment_id
    # The next plan finds the engine there.
    assert _plan().image_present is True

    assert lifecycle.stop_deployment(plan.deployment_id)["status"] == "stopped"
    assert mac.native_runs == {}


def test_an_engine_that_cannot_be_fetched_fails_the_run_with_the_reason(
    mac, monkeypatch
):
    def refuse(*_a, **_kw):
        raise NodeOperationError(MAC, "HashMismatch", "not the bytes named")

    monkeypatch.setattr(mac, "fetch_artifact", refuse)
    record = lifecycle.start(_plan(), wait=True)
    assert record["status"] == "error"
    assert "not the bytes named" in record["error_message"]
    assert mac.native_runs == {}


def test_a_stop_during_the_download_is_not_a_failure(mac, monkeypatch):
    def cancelled(*_a, **_kw):
        raise NodeOperationError(MAC, "DownloadCancelled", "cancelled")

    monkeypatch.setattr(mac, "fetch_artifact", cancelled)
    assert lifecycle.start(_plan(), wait=True)["status"] == "stopped"


def test_the_macs_home_is_put_where_the_home_is_named():
    home = "/Users/me"
    assert launch._expanded("~/a", home) == "/Users/me/a"
    assert launch._expanded("--model=~/a", home) == "--model=/Users/me/a"
    assert launch._expanded("a~/b", home) == "a~/b"
    assert launch._at_home(state.HF_CACHE_IN_CONTAINER) == "~/.cache/huggingface"
    assert launch._at_home("--dir /home/spark --x=/home/spark") == "--dir ~/ --x=~/"
    for other in ("/home/sparky/a", "/mnt/home/spark/a", "/home/spark.old"):
        assert launch._at_home(other) == other
    assert launch._expanded("~/", home) == "/Users/me/"


def _preflight(mac, **changes):
    plan = {**_plan().to_dict(), **changes}
    return tools.preflight.run(plan=plan, services=lambda _node: mac)


def _by_id(report):
    return {check["id"]: check for check in report["checks"]}


def test_the_preflight_judges_a_mac_as_a_mac(mac):
    report = _preflight(mac)
    checks = _by_id(report)
    assert report["blocking"] == []
    # Nothing a Mac has not got is asked about.
    assert not {"docker", "nvidia_toolkit", "fabric", "memory_shape"} & set(checks)
    assert checks["gpu"]["status"] == "pass"
    assert "Apple M6" in checks["gpu"]["observed"]
    assert checks["image"]["title"] == "Engine"
    assert checks["image"]["delay_bytes"] == _plan().artifact["size"]
    said = str([(c["observed"], c["remedy"]) for c in report["checks"]])
    for word in ("nvidia-smi", "container", "engine image"):
        assert word not in said


def test_the_preflight_sees_an_engine_that_is_there(mac):
    launch.fetch(mac, _plan(), MAC)
    assert _by_id(_preflight(mac))["image"]["status"] == "pass"


def test_a_mac_whose_agent_cannot_say_is_not_blocked(mac, monkeypatch):
    def refuse(*_a, **_kw):
        raise NodeOperationError(MAC, "Unsupported", "command carries no op")

    plan = _plan()
    monkeypatch.setattr(mac, "get_artifact", refuse)
    report = tools.preflight.run(plan=plan.to_dict(), services=lambda _node: mac)
    engine = _by_id(report)["image"]
    assert engine["status"] == "warn" and "carries no op" in engine["observed"]


def test_a_mac_with_a_busy_port_is_blocked(mac):
    busy = tools.preflight.SIM_LISTENING_PORTS[0]
    assert _by_id(_preflight(mac, port=busy))["ports"]["status"] == "fail"


@pytest.mark.parametrize(
    "available, status, said",
    [(0, "pass", "0.0 GB"), (None, "warn", "unknown")],
)
def test_no_free_memory_is_not_unknown_memory(available, status, said):
    from spark_pulse.agent import checks as nc
    from spark_pulse.mock.preflight import _real as preflight

    reply = nc.NodeChecks(
        gpus=[nc.Gpu(0, "Apple M6")],
        mem_total_bytes=16,
        mem_available_bytes=available,
    )
    check = preflight._check_mac_gpu(
        preflight.NodeTarget(id="m", label="mini", address=MAC),
        preflight._NodeFacts(reply=reply),
        nc.Finding(check="gpu", kind="gpu", status="ok", reason="gpu.unified"),
    )
    assert check.status == status and said in check.observed
