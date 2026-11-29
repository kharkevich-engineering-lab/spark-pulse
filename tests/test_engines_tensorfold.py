"""TensorFold's native engine, solo and as ``--tp`` ranks across two nodes.

Nothing here is evidence that it works on hardware. What these tests hold is
what rendering can witness: one node renders the plain serve line, two nodes
render the same line on every rank with ``--tp/--rank/--master/--master-port``,
the rendezvous prefers the verified fabric address, and a spec that claims the
cluster without declaring the style is refused with the fix in the message.
"""

from __future__ import annotations

from typing import Any

import pytest

from spark_pulse.engines import EngineError, EngineSpec, NodeInfo, Topology
from spark_pulse.engines.registry import ENGINE_CLASSES, engine_class
from spark_pulse.engines.tensorfold import (
    TENSORFOLD_STYLE,
    TensorfoldEngine,
    rendezvous_address,
)

MODEL = "nvidia/Qwen3.8-Flash-Next-NVFP4"
RECIPE = {
    "id": "qwen38-flash-next",
    "model": MODEL,
    "recipe_version": "2",
    "params": {"max_model_len": 262144, "max_num_seqs": 16},
    "engines": {"tensorfold": {"args": "--kv-dtype fp8"}},
}
SNAPSHOT = (
    "/home/spark/.cache/huggingface/hub/models--nvidia--Qwen3.8-Flash-Next-NVFP4"
    "/snapshots/abc123"
)

HEAD = NodeInfo(
    host="spark-a",
    ip="10.0.0.1",
    eth_if="enp1s0f1np1",
    ib_if="rocep1s0f1",
    fabric_addresses=("10.1.0.11", "10.2.0.11"),
)
WORKER = NodeInfo(
    host="spark-b",
    ip="10.0.0.2",
    eth_if="enp1s0f1np1",
    ib_if="rocep1s0f1",
    fabric_addresses=("10.1.0.12", "10.2.0.12"),
)
TWO_NODES = Topology(nodes=[HEAD, WORKER])


def spec(**runtime: Any) -> EngineSpec:
    base: dict[str, Any] = {
        "serve": "tensorfold-native serve",
        "model_arg": "positional",
        "ports": {"api": 8080, "rendezvous": 29551},
        "multi_node": {
            "style": TENSORFOLD_STYLE,
            "extra_args": ["--prompt-cache-gib", "0"],
        },
        "param_flags": {
            "port": "--port",
            "host": "--host",
            "max_model_len": "--context",
            "max_num_seqs": "--parallel",
        },
    }
    base.update(runtime)
    return EngineSpec(
        schema_version="1",
        engine="tensorfold",
        variant="default",
        image="example.invalid/tensorfold",
        version="0.1.0",
        runtime=base,
        capabilities={"solo": True, "cluster": True, "mesh": False},
    )


def test_registered_by_name_and_by_style() -> None:
    assert ENGINE_CLASSES["tensorfold"] is TensorfoldEngine
    assert engine_class(spec()) is TensorfoldEngine
    forked = spec().model_copy(update={"engine": "tensorfold-fork"})
    assert engine_class(forked) is TensorfoldEngine


def test_one_node_is_the_plain_serve_line() -> None:
    launch = TensorfoldEngine(spec()).render(RECIPE)
    assert launch.command == (
        f"tensorfold-native serve {MODEL} --host 0.0.0.0 --port 8080 "
        "--context 262144 --parallel 16 --kv-dtype fp8"
    )
    assert "--tp" not in launch.command


def test_two_nodes_render_the_same_line_on_every_rank() -> None:
    engine = TensorfoldEngine(spec())
    head = engine.render(RECIPE, topology=TWO_NODES, node_rank=0)
    worker = engine.render(RECIPE, topology=TWO_NODES, node_rank=1)
    shared = (
        f"tensorfold-native serve {MODEL} --host 0.0.0.0 --port 8080 "
        "--context 262144 --parallel 16 --tp 2 --rank {rank} "
        "--master 10.1.0.11 --master-port 29551 --prompt-cache-gib 0 "
        "--kv-dtype fp8"
    )
    assert head.command == shared.format(rank=0)
    assert worker.command == shared.format(rank=1)
    assert worker.host == "spark-b"
    assert worker.env["NCCL_SOCKET_IFNAME"] == "enp1s0f1np1"
    assert worker.env["NCCL_IB_HCA"] == "rocep1s0f1"


def test_rendezvous_falls_back_to_the_registered_address() -> None:
    bare_head = NodeInfo(host="spark-a", ip="10.0.0.1")
    address, reason = rendezvous_address(bare_head, [WORKER])
    assert address == "10.0.0.1"
    assert "registered address" in reason
    assert rendezvous_address(HEAD, [WORKER])[0] == "10.1.0.11"


def test_snapshot_build_is_handed_the_directory() -> None:
    engine = TensorfoldEngine(spec(model_arg="snapshot"))
    assert engine.resolves_model_file()
    assert engine.choose_model_file(RECIPE, ["config.json", "a.safetensors"])[0] == (
        "config.json"
    )
    assert engine.choose_model_file(RECIPE, ["a.safetensors"])[0] == ""
    resolved = engine.render(
        RECIPE, topology=TWO_NODES, node_rank=1, model_file=f"{SNAPSHOT}/config.json"
    )
    assert resolved.command.startswith(f"tensorfold-native serve {SNAPSHOT} --host")
    unresolved = engine.render(RECIPE, topology=TWO_NODES, node_rank=0)
    assert unresolved.command.startswith(f"tensorfold-native serve {MODEL} --host")
    assert not TensorfoldEngine(spec()).resolves_model_file()


def test_cluster_claim_without_the_style_is_refused() -> None:
    engine = TensorfoldEngine(spec(multi_node={"style": "none"}))
    ok, reason = engine.supports_size(2)
    assert not ok and TENSORFOLD_STYLE in reason
    with pytest.raises(EngineError):
        engine.render(RECIPE, topology=TWO_NODES)


def test_three_nodes_and_bad_ranks_are_refused() -> None:
    engine = TensorfoldEngine(spec())
    third = NodeInfo(host="spark-c", ip="10.0.0.3")
    assert not engine.supports_size(3)[0]
    with pytest.raises(EngineError):
        engine.render(RECIPE, topology=Topology(nodes=[HEAD, WORKER, third]))
    with pytest.raises(EngineError):
        engine.render(RECIPE, topology=TWO_NODES, node_rank=2)
