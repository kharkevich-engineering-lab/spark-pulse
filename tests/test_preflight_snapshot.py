"""The pre-flight's output on the simulation profiles, pinned (#364, #365).

Moving the node-local checks into the agent must not change what an operator
reads. ``fixtures/preflight_simulation_before_364.json`` is the report the
pre-flight produced on the SPARK and WORKSTATION profiles *before* the move —
captured from the code that sent shell to the agent — for a solo run, a solo run
whose API port is taken, and a two-node run, each over the same container and
model fakes. The report now comes from typed findings the simulated agent judges,
and every check, status, reading and sentence must be the one that was captured.

One sentence is deliberately different and is normalised below: the
reachability check used to say a peer was reached "over SSH", which stopped being
true when the pre-flight moved onto the agent.

And one was rewritten in the fixture itself: a model the control node holds and
a worker lacks used to read "must be copied first" with a ``POST …/sync`` to
make before deploying. The deploy makes that copy now, and the check says so.
The hints name the page to go to, never an API route, and were rewritten in the
fixture with that change.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spark_pulse.mock import node_registry
from spark_pulse.mock import preflight as simulated
from spark_pulse.mock import profiles
from spark_pulse.tools.preflight import NodeTarget

FIXTURE = Path(__file__).parent / "fixtures" / "preflight_simulation_before_364.json"

DIGEST = "sha256:" + "a1" * 32
IMAGE = f"ghcr.io/lab/spark-pulse-engine/vllm@{DIGEST}"
MODEL = "org/model-8b"
MODEL_BYTES = 16_000_000_000
IMAGE_BYTES = 26_843_545_600


class Service:
    def image_info(self, ref: str) -> None:
        return None


def presence(model: str, nodes: list[str], **_: Any) -> dict[str, Any]:
    def row(node: str) -> dict[str, Any]:
        return {
            "node": node,
            "state": "absent",
            "present": False,
            "reason": "",
            "bytes_expected": MODEL_BYTES,
            "bytes_present": 0,
            "files_present": 0,
            "files_expected": 42,
            "missing": [],
            "missing_count": 0,
            "error": None,
        }

    local = row("local")
    local.update(
        state="verified", present=True, bytes_present=MODEL_BYTES, files_present=42
    )
    return {
        "model": model,
        "revision": "abc",
        "local": True,
        "local_state": "verified",
        "local_report": local,
        "nodes": [row(n) for n in nodes],
    }


def targets() -> tuple[NodeTarget, NodeTarget]:
    ids = {n.address: n.id for n in node_registry.list_nodes()}
    control = NodeTarget(
        id=ids["192.168.1.100"],
        label="spark-01",
        address="192.168.1.100",
        is_control_plane=True,
        ethernet_interface="enp1s0f1np1",
        infiniband_interfaces=("rocep1s0f1",),
        ranks=(0,),
    )
    peer = NodeTarget(
        id=ids["10.0.0.11"],
        label="spark-02",
        address="10.0.0.11",
        ssh_user="spark",
        ethernet_interface="enp1s0f1np1",
        infiniband_interfaces=("rocep1s0f1", "ib9"),
        ranks=(1,),
    )
    return control, peer


def plan(nodes: int, port: int = 9000) -> dict[str, Any]:
    return {
        "recipe_id": "bundled/demo",
        "engine": "vllm",
        "variant": "default",
        "image_ref": IMAGE,
        "image_size_bytes": IMAGE_BYTES,
        "model": MODEL,
        "port": port,
        "rendezvous_port": 29501,
        "nodes": [],
        "node_count": nodes,
        "ranks": [{"node_rank": i, "env": {}} for i in range(nodes)],
    }


def capture() -> dict[str, Any]:
    out: dict[str, Any] = {}
    control, peer = targets()
    for name, profile in (
        ("spark", profiles.SPARK),
        ("workstation", profiles.WORKSTATION),
    ):
        profiles.reset()
        for target in (control, peer):
            profiles.use(target.address, profile)
        scenarios = {
            "solo": ([control], plan(1)),
            "solo_busy_port": ([control], plan(1, port=8100)),
            "pair": ([control, peer], plan(2)),
        }
        for label, (nodes, the_plan) in scenarios.items():
            report = simulated.run(
                plan=the_plan,
                targets=nodes,
                services=lambda node: Service(),
                model_presence=presence,
                model_config=lambda _model: None,
            )
            report.pop("checked_at", None)
            out[f"{name}/{label}"] = json.loads(json.dumps(report, default=str))
    return out


@pytest.fixture(autouse=True)
def clean():
    profiles.reset()
    node_registry.reset()
    yield
    profiles.reset()
    node_registry.reset()


def _as_before(text: str) -> str:
    return text.replace("through its agent", "over SSH")


def test_the_simulated_profiles_report_what_they_reported_before_the_move():
    expected = json.loads(FIXTURE.read_text())
    got = json.loads(_as_before(json.dumps(capture(), sort_keys=True)))
    assert sorted(got) == sorted(expected)
    for key in expected:
        assert got[key] == expected[key], key


def test_the_pinned_report_covers_both_profiles_and_every_node_local_check():
    expected = json.loads(FIXTURE.read_text())
    assert {k.split("/")[0] for k in expected} == {"spark", "workstation"}
    ids = {c["id"] for report in expected.values() for c in report["checks"]}
    assert {
        "reachability",
        "docker",
        "nvidia_toolkit",
        "gpu",
        "ports",
        "interfaces",
        "disk",
        "memory_shape",
    } <= ids
    # A Podman node has its own host checks, pinned beside Docker's.
    assert {"podman_socket", "subuid"} <= ids
