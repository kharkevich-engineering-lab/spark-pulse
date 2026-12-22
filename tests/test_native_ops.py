"""A Mac's runs and engines, from the control plane's side (#524, #525)."""

from __future__ import annotations

import asyncio

import pytest

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent.errors import NodeOperationError
from spark_pulse.agent.sync_service import AgentNodeService
from spark_pulse.mock import profiles
from spark_pulse.mock.docker import MockDockerService
from spark_pulse.tools.docker import ContainerMetadata

SHA = "a" * 64
ENTRY = "llama/llama-server"
URL = "https://example.invalid/llama.tar.gz"
METADATA = ContainerMetadata(deployment="d1", recipe="r", image="llama-cpp", rank=0)
MAC = "10.9.0.7"


async def test_the_bridge_carries_every_native_operation(agent_server, join_agent):
    asked: list[pb.Command] = []
    ref = pb.ArtifactRef(present=True, path=f"/engines/{ENTRY}")
    run = pb.ContainerInfo(id="com.sparkpulse.run.r1", name="r1", status="running")
    said = {
        "run_native": ("container", pb.ContainerRef(found=True, container=run)),
        "stop_native": ("boolean", pb.BoolValue(value=True)),
        "get_native_status": (
            "status",
            pb.ContainerStatus(
                status="exited", state_json='{"ExitCode": 137, "Signal": 9}'
            ),
        ),
        "get_native_logs": ("text", pb.StringValue(value="tail")),
        "list_native": ("containers", pb.ContainerList(containers=[run])),
        "get_artifact": ("artifact", ref),
        "fetch_artifact": ("artifact", ref),
    }

    def handler(command: pb.Command) -> pb.CommandResult:
        asked.append(command)
        field, value = said[command.WhichOneof("op")]
        result = pb.CommandResult(command_id=command.command_id)
        getattr(result, field).CopyFrom(value)
        return result

    node = await join_agent("mac", handler=handler)
    service = AgentNodeService(
        agent_server.hub, node.node_id, asyncio.get_running_loop(), timeout=10
    )

    async def call(method, *args, **kwargs):
        return await asyncio.to_thread(getattr(service, method), *args, **kwargs)

    info = await call("run_native", "r1", ["/e/x", "--port", 1], {"A": 1}, METADATA)
    assert (info.name, info.status) == ("r1", "running")
    sent = asked[-1].run_native
    assert list(sent.argv) == ["/e/x", "--port", "1"]
    assert dict(sent.env_vars) == {"A": "1"}
    assert sent.metadata.deployment == "d1"

    assert await call("stop_native", "r1") is True
    assert (await call("get_native_status", "r1"))["state"]["Signal"] == 9
    assert await call("get_native_logs", "r1", 5) == "tail"
    assert asked[-1].get_native_logs.tail == 5
    assert [r.name for r in await call("list_native", {"k": "v"})] == ["r1"]
    assert dict(asked[-1].list_native.labels) == {"k": "v"}
    assert (await call("get_artifact", "llama-cpp", SHA, ENTRY)).present
    fetched = await call("fetch_artifact", "llama-cpp", URL, SHA, 7, ENTRY)
    assert fetched.path == ref.path
    assert asked[-1].fetch_artifact.size_bytes == 7
    assert asked[-1].fetch_artifact.want_progress is False

    before = len(asked)
    with pytest.raises(NodeOperationError, match="cancelled"):
        await call(
            "fetch_artifact", "llama-cpp", URL, SHA, 7, ENTRY, cancel=lambda: True
        )
    assert len(asked) == before


@pytest.fixture
def mac(monkeypatch):
    real = profiles.profile_for
    monkeypatch.setattr(
        profiles,
        "profile_for",
        lambda address: profiles.MAC_MINI_M6 if address == MAC else real(address),
    )
    service = MockDockerService()
    service.address = MAC
    return service


def test_a_simulated_mac_runs_only_an_engine_it_holds(mac):
    with pytest.raises(NodeOperationError, match="not an installed engine"):
        mac.run_native("r1", ["/bin/sh"], {}, METADATA)
    assert not mac.get_artifact("llama-cpp", SHA, ENTRY).present
    seen: list[dict] = []
    engine = mac.fetch_artifact(
        "llama-cpp", URL, SHA, 7, ENTRY, progress=seen.append
    ).path
    assert seen[-1]["bytes_done"] == 7
    assert mac.get_artifact("llama-cpp", SHA, ENTRY).path == engine

    # Another program of the same archive takes nothing from the first.
    mac.fetch_artifact("llama-cpp", URL, SHA, 7, "llama/llama-bench")

    info = mac.run_native("r1", [engine, "-m", "x"], {}, METADATA)
    assert info.status == "running"
    assert [r.name for r in mac.list_native(info.labels)] == ["r1"]
    assert mac.list_native({"spark-pulse.deployment": "other"}) == []
    with pytest.raises(NodeOperationError, match="already on this node"):
        mac.run_native("r1", [engine], {}, METADATA)

    mac.end_native("r1", signal=9)
    status = mac.get_native_status("r1")
    assert (status["status"], status["running"]) == ("exited", False)
    assert status["state"]["ExitCode"] == 137
    assert mac.stop_native("r1") is True
    assert mac.stop_native("r1") is False
    assert mac.get_native_status("r1")["status"] == "missing"


def test_a_linux_node_has_no_native_runs():
    service = MockDockerService()
    for ask in (
        lambda: service.list_native(),
        lambda: service.get_artifact("llama-cpp", SHA, ENTRY),
    ):
        with pytest.raises(NodeOperationError, match="needs macOS"):
            ask()
