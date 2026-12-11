"""Multi-node deployments, at every size this hardware has a topology for.

**Nothing here is evidence that multi-node works.** There is one DGX Spark, so
no test in this repository can show that a rendezvous forms across machines,
that NCCL picks the fabric, or that workers-first ordering avoids the
ten-minute collective timeout. What these tests assert is what simulation can
actually witness:

* what is *rendered* — the rendezvous flags and the interface pinning each
  rank is handed, and where they came from;
* what *order* things happen in — workers created first, rank zero last,
  teardown the other way round;
* what is *refused*, and whether the refusal says why;
* what is *booked* — which node each container landed on, and that a rank
  nobody could reach is recorded as an outstanding orphan rather than assumed
  gone.

The transport underneath is ``mock.node_service``: one in-memory container
service per node behind a wrapper that can fail the two ways a real node
fails. Every node has its own Docker, which is the property that matters — an
answer for the wrong node is then visibly the wrong containers rather than a
plausible-looking right answer, and that is precisely what the shared-daemon
arrangement this replaced could not show.

The two failure modes are kept apart here because production keeps them
apart: a node whose agent is not connected raises
:class:`~spark_pulse.agent.errors.NodeUnreachable` and its ranks are
*unknown*; a node whose Docker daemon refuses raises, and that failure is
definite. Releasing a rank's GPU on the first of those is how two gangs end up
on one device, so simulation has to be able to produce both.

The size-one class at the end is the safety property the whole convergence
rests on: at one node nothing about this changed.
"""

from __future__ import annotations

import importlib
import threading
import time
from typing import Any
from unittest.mock import patch

import pytest

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.engines import MAX_CLUSTER_NODES, EngineRegistry, reset_registry
from spark_pulse.mock import docker as mock_docker
from spark_pulse.mock import node_service as mock_node_service
from spark_pulse.tools.discovery import MESH_NCCL_ENV
from spark_pulse.tools.labels import RANK_LABEL, WORLD_SIZE_LABEL
from spark_pulse.agent.errors import NodeUnreachable

# See test_tools_native_runtime.py: under SIMULATION_MODE the package attribute
# is the mock re-export, so hold the real module to patch its globals.
nr = importlib.import_module("spark_pulse.tools.native_runtime")
docker_lifecycle = importlib.import_module(
    "spark_pulse.tools.backends.docker.lifecycle"
)
docker_state = importlib.import_module("spark_pulse.tools.backends.docker.state")

#: The control node, as the simulated registry seeds it. Simulation resolves
#: this address to this machine, so rank zero runs on the control node's own
#: container service and every other rank on that node's own — the real shape,
#: where the difference between them is a node id and nothing else.
CONTROL = "192.168.1.100"

#: Peers, in the order ranks are assigned. The first is seeded; the rest this
#: module enrolls, because four nodes is the largest topology NVIDIA publishes
#: anything for and the registry has to hold them before a plan can name them.
PEERS = ["10.0.0.11", "10.0.0.12", "10.0.0.13"]

FLEET = [CONTROL, *PEERS]

#: What a *verified* fabric apply recorded on each of them — NETWORKING.md's
#: scheme, a ``/24`` per cable with ``.11`` for the first machine. Note that
#: none of these shares a network with the addresses above: the registered
#: address is the management NIC, which on the real pair is Wi-Fi, and the
#: whole point of recording these is that they are a different wire.
FABRIC = {
    address: (f"192.168.177.{11 + index}", f"192.168.178.{11 + index}")
    for index, address in enumerate(FLEET)
}

#: A recipe whose parallelism can be dialled to the node count. One GPU per
#: node means the world size *is* the node count, so tp has to track it.
RECIPE = {
    "id": "multinode",
    "name": "Multi-node",
    "model": "Qwen/Qwen3-8B",
    "container": "vllm-node",
    "command": (
        "vllm serve Qwen/Qwen3-8B --port {port} "
        "--tensor-parallel-size {tensor_parallel}"
    ),
    "defaults": {"port": 8000, "tensor_parallel": 1},
    "mods": [],
    "env": {},
}

#: SGLang declares ``mesh: false``: it claims the two-node arrangement and
#: nothing above it.
SGLANG_RECIPE = {
    "id": "multinode-sglang",
    "name": "Multi-node SGLang",
    "model": "Qwen/Qwen3-8B",
    "recipe_version": "2",
    "engine": "sglang",
    "container": "",
    "command": "",
    "defaults": {"port": 30000},
    "mods": [],
    "env": {},
}

#: llama.cpp over its RPC backend. The variant is not in the recipe: a recipe
#: names the *engine*, and ``llama-cpp/prism`` is what a deploy asks for.
LLAMA_RPC_RECIPE = {
    "id": "multinode-llama-rpc",
    "name": "Bonsai over RPC",
    "model": "PrismML/Bonsai-2-27B-GGUF",
    "recipe_version": "2",
    "engine": "llama-cpp",
    "container": "",
    "command": "",
    "defaults": {"port": 8080},
    "mods": [],
    "env": {},
}

RECIPES = {r["id"]: r for r in (RECIPE, SGLANG_RECIPE, LLAMA_RPC_RECIPE)}

CATALOGUE = [
    {"id": "Qwen/Qwen3-8B", "source": "hf", "path": "/models/qwen3-8b"},
    {
        "id": "PrismML/Bonsai-2-27B-GGUF",
        "source": "hf",
        "path": "/models/bonsai-2-27b",
    },
]


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def registry(tmp_path):
    """Bundled engine specs only — no index fetching, no network."""
    reset_registry()
    with patch.object(type(config), "engine_indexes", property(lambda self: [])):
        instance = EngineRegistry(cache_dir=tmp_path / "engine-cache")
        with patch(
            "spark_pulse.tools.backends.docker.planning.get_registry",
            return_value=instance,
        ):
            yield instance
    reset_registry()


@pytest.fixture
def fleet(tmp_path, registry):
    """Four enrolled Sparks, a temp record file, and a clean transport.

    The peers are reached through the process-wide simulated transport, which
    is what :func:`native_runtime.rank_services` resolves to on its own — so
    the tests below drive the production resolver rather than handing
    ``start`` a services callable of their own.

    What is yielded is the ``mock.node_service`` module itself: the fleet is
    process-wide state, not an object a test holds, because the resolver under
    test finds it the same way production finds the hub.
    """
    mock_node_service.reset()
    mock_docker.reset_mock()
    # Peers carry a different management link name from the control node, on
    # purpose: interface names are per machine, and a test where every node
    # happens to share one cannot tell a per-node lookup from a global.
    existing = {node.address: node for node in tools.node_registry.list_nodes()}
    control = existing.get(CONTROL)
    if control is not None:
        tools.node_registry.update_node(control.id, fabric_addresses=FABRIC[CONTROL])
    for index, address in enumerate(PEERS, start=1):
        fields = {
            "ssh_user": "spark",
            "ethernet_interface": "enp1s0",
            "infiniband_interfaces": ("ib0", "ib1"),
        }
        node = existing.get(address)
        if node is None:
            node = tools.node_registry.add_node(
                name=f"spark-{index + 1:02d}", address=address, **fields
            )
            fields = {}
        # A verified apply is the only thing that writes these, and a fleet
        # without them can only ever show the fallback — so the simulated one
        # has them, exactly as ``mock.node_registry`` seeds the two it ships.
        tools.node_registry.update_node(
            node.id, **fields, fabric_addresses=FABRIC[address]
        )
    with (
        patch.object(tools.deployment_records, "RECORDS_FILE", tmp_path / "deps.json"),
        patch.object(
            tools.recipes,
            "get_recipe",
            side_effect=lambda rid, *a, **kw: RECIPES.get(rid),
        ),
        patch.object(
            tools.models,
            "get_model",
            side_effect=lambda mid: next(
                (m for m in CATALOGUE if m["id"] == mid), None
            ),
        ),
    ):
        yield mock_node_service
    mock_node_service.reset()
    mock_docker.reset_mock()


def plan_for(size: int, **overrides: Any):
    """A plan across the first ``size`` machines of the fleet."""
    return nr.plan(
        "multinode",
        nodes=FLEET[:size],
        solo=False,
        params={"tensor_parallel": size},
        deployment_id=overrides.pop("deployment_id", f"dep{size}"),
        **overrides,
    )


def peer_docker(fleet, address: str):
    """One simulated peer's own Docker, for setting a node up or reading it."""
    return fleet.docker_for(tools.node_service.peer_node(address))


def _is_launch(entry: dict) -> bool:
    """Whether this call is a rank's *serve* exec, not some other exec.

    The serve command redirects to ``/proc/1/fd/1`` so the engine's output
    lands on the container's own stdout; nothing else spark-pulse execs does.
    """
    if entry["op"] != "exec_in_container":
        return False
    command = entry["args"][1] if len(entry["args"]) > 1 else ""
    text = " ".join(command) if isinstance(command, (list, tuple)) else str(command)
    return "/proc/1/fd/1" in text


def containers_on(fleet, address: str) -> list[str]:
    """Container names live on one node, per that node's own docker store."""
    if tools.node_service.is_local_address(address):
        return sorted(
            c.name for c in mock_docker._get_service().list_managed_containers()
        )
    return fleet.containers_on(address)


def local_containers() -> list[str]:
    """Container names live on this machine."""
    return sorted(
        c.name for c in mock_docker._get_service().client.containers.list(all=True)
    )


# ── Rendering, at every size ─────────────────────────────────────────────────


@pytest.mark.parametrize("size", [2, 3, 4])
class TestRendering:
    """What each rank is handed. Rendered, not run."""

    def test_every_rank_gets_the_same_rendezvous_and_its_own_rank_number(
        self, fleet, size
    ):
        plan = plan_for(size)

        assert plan.node_count == size
        assert [r["node_rank"] for r in plan.ranks] == list(range(size))
        for rank, entry in enumerate(plan.ranks):
            command = entry["command"]
            assert f"--nnodes {size}" in command
            assert f"--node-rank {rank}" in command
            # Every rank rendezvouses through rank zero's address, which is
            # the head's — never its own.
            assert f"--master-addr {CONTROL}" in command
            assert ("--headless" in command) is (rank > 0)

    def test_pinning_comes_from_each_node_s_own_registry_record(self, fleet, size):
        """Find-or-fail names, so they are the node's own or nothing.

        This is the wiring the deleted ``tools/network.py`` never had: the
        names are per machine, and the registry is where an operator records
        which link on *that* Spark carries the fabric.
        """
        plan = plan_for(size)
        by_address = {n.address: n for n in tools.node_registry.list_nodes()}

        for rank, entry in enumerate(plan.ranks):
            record = by_address[FLEET[rank]]
            env = entry["env"]
            assert env["NCCL_SOCKET_IFNAME"] == record.ethernet_interface
            assert env["GLOO_SOCKET_IFNAME"] == record.ethernet_interface
            if record.infiniband_interfaces:
                assert env["NCCL_IB_HCA"] == ",".join(record.infiniband_interfaces)
            # The rank's own address, not the head's.
            assert env["VLLM_HOST_IP"] == entry["host"]

        # And they really do differ per machine, or the test would pass on a
        # single value copied to every rank.
        assert len({e["env"]["NCCL_SOCKET_IFNAME"] for e in plan.ranks}) > 1

    def test_one_container_per_rank_named_with_the_generation(self, fleet, size):
        plan = plan_for(size)

        assert [r.container.name for r in plan.rank_plans] == [
            f"spark-pulse-dep{size}-r{rank}-g1" for rank in range(size)
        ]
        for rank, rank_plan in enumerate(plan.rank_plans):
            assert rank_plan.container.labels[RANK_LABEL] == str(rank)
            assert rank_plan.container.labels[WORLD_SIZE_LABEL] == str(size)
        # Only rank zero serves the API; two ranks binding one port collide.
        assert all(not r.container.port_mappings for r in plan.rank_plans[1:])


# ── The lifecycle, at every size ─────────────────────────────────────────────


@pytest.mark.parametrize("size", [2, 3, 4])
class TestLifecycle:
    """Plan, start, list, stop, delete — the general path, N machines wide."""

    def test_each_rank_lands_on_its_own_machine(self, fleet, size):
        plan = plan_for(size)

        nr.start(plan, wait=True)

        assert local_containers() == [f"spark-pulse-dep{size}-r0-g1"]
        for rank, address in enumerate(FLEET[1:size], start=1):
            assert containers_on(fleet, address) == [
                f"spark-pulse-dep{size}-r{rank}-g1"
            ]

    def test_workers_are_launched_first_and_rank_zero_last(self, fleet, size):
        """Upstream's two phases, and its order within each.

        ``launch-cluster.sh`` creates the head container first (line 1097) and
        then each worker (1106), and only once every container exists does it
        run the serve command — workers in the background (1207-1222) and rank
        zero last (1234-1241). Rank zero is local here, so it never appears on
        the wire; what the peers show is the relative order among themselves
        and, more importantly, that no rank was launched while another was
        still being created.
        """
        plan = plan_for(size)

        nr.start(plan, wait=True)

        runs = [e["host"] for e in fleet.calls if e["op"] == "run_container"]
        launches = [e["host"] for e in fleet.calls if _is_launch(e)]
        assert runs == FLEET[1:size]
        assert launches == list(reversed(FLEET[1:size]))

        kinds = [
            "run" if entry["op"] == "run_container" else "launch"
            for entry in fleet.calls
            if entry["op"] == "run_container" or _is_launch(entry)
        ]
        assert kinds == ["run"] * (size - 1) + ["launch"] * (size - 1)

    def test_the_record_lists_every_rank_and_its_node(self, fleet, size):
        plan = plan_for(size)
        record = nr.start(plan, wait=True)

        assert record["status"] == "running"
        assert record["node_count"] == size
        assert [r["node"] for r in record["ranks"]] == FLEET[:size]
        assert [r["is_head"] for r in record["ranks"]] == [True] + [False] * (size - 1)

    def test_listing_reports_it_once_at_its_real_size(self, fleet, size):
        nr.start(plan_for(size), wait=True)

        listed = [d for d in nr.list_deployments() if d["id"] == f"dep{size}"]
        assert len(listed) == 1
        assert listed[0]["node_count"] == size
        assert listed[0]["status"] == "running"

    def test_stop_tears_every_rank_down_head_first(self, fleet, size):
        nr.start(plan_for(size), wait=True)
        before = len(fleet.calls)

        record = nr.stop_deployment(f"dep{size}")

        assert record["status"] == "stopped"
        assert record["orphans"] == []
        assert local_containers() == []
        for address in FLEET[1:size]:
            assert containers_on(fleet, address) == []
        stops = [
            entry["host"]
            for entry in fleet.calls[before:]
            if entry["op"] == "stop_container"
        ]
        # Rank zero is local and stops first, off the wire; the peers follow
        # in rank order, so the rendezvous collapses before the workers wait.
        assert stops == FLEET[1:size]

    def test_delete_drops_the_record_once_every_rank_is_confirmed_gone(
        self, fleet, size
    ):
        nr.start(plan_for(size), wait=True)

        assert nr.delete_deployment(f"dep{size}") is True
        assert nr.get_deployment(f"dep{size}") is None
        for address in FLEET[1:size]:
            assert containers_on(fleet, address) == []


# ── Refusals ─────────────────────────────────────────────────────────────────


class TestRefusals:
    """Every size that cannot work is refused at plan time, by name."""

    def test_a_size_above_the_published_topology_is_refused(self, fleet):
        tools.node_registry.add_node(name="spark-05", address="10.0.0.14")
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=[*FLEET, "10.0.0.14"],
                solo=False,
                params={"tensor_parallel": 5},
            )
        reason = str(exc.value)
        assert str(MAX_CLUSTER_NODES) in reason
        assert "nothing above four" in reason

    def test_an_engine_that_claims_no_mesh_is_refused_above_two_nodes(self, fleet):
        """SGLang declares ``mesh: false``, and three nodes is not a pair.

        Above two the reference wants a QSFP switch or, at three, the
        switchless ring — and either way a daisy chain sustains 100G between
        each pair rather than 200G (``docs/NETWORKING.md`` line 43). The
        refusal has to say that, not just "no".
        """
        assert (
            nr.plan(
                "multinode-sglang",
                nodes=FLEET[:2],
                solo=False,
                params={"tensor_parallel": 2},
            ).node_count
            == 2
        )

        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode-sglang",
                nodes=FLEET[:3],
                solo=False,
                params={"tensor_parallel": 3},
            )
        reason = str(exc.value)
        assert "mesh: false" in reason
        assert "100G between each pair" in reason

    def test_a_node_the_registry_has_never_seen_is_refused(self, fleet):
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=[CONTROL, "10.9.9.9"],
                solo=False,
                params={"tensor_parallel": 2},
            )
        reason = str(exc.value)
        assert "10.9.9.9" in reason
        assert "find-or-fail" in reason

    def test_more_nodes_than_the_registry_holds_is_refused_by_count(self, fleet):
        for node in tools.node_registry.list_nodes():
            if not node.is_control_plane:
                tools.node_registry.remove_node(node.id)

        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=[CONTROL, "10.0.0.11"],
                solo=False,
                params={"tensor_parallel": 2},
            )
        assert "2 nodes were requested but the registry holds 1" in str(exc.value)

    def test_the_same_machine_twice_is_refused(self, fleet):
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=[CONTROL, CONTROL],
                solo=False,
                params={"tensor_parallel": 2},
            )
        assert "listed twice" in str(exc.value)

    def test_parallelism_larger_than_the_topology_is_refused(self, fleet):
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=FLEET[:2],
                solo=False,
                params={"tensor_parallel": 4},
            )
        reason = str(exc.value)
        assert "one GPU per node" in reason
        assert "need 4, have 2" in reason

    def test_parallelism_smaller_than_the_topology_is_refused(self, fleet):
        """Upstream trimmed the spare peers. Refusing says what would happen."""
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=FLEET[:3],
                solo=False,
                params={"tensor_parallel": 2},
            )
        reason = str(exc.value)
        assert "only occupies 2" in reason
        # Upstream trimmed the spare peer silently. vLLM would not have let it:
        # above one node it requires --nnodes to divide the world size exactly.
        assert "divide the world size exactly" in reason

    def test_pipeline_parallelism_that_needs_more_machines_is_refused(self, fleet):
        with pytest.raises(nr.NativeRuntimeError) as exc:
            nr.plan(
                "multinode",
                nodes=FLEET[:2],
                solo=False,
                params={"tensor_parallel": 2},
                extra_args=["--pipeline-parallel-size", "2"],
            )
        assert "need 4, have 2" in str(exc.value)


# ── Failure semantics ────────────────────────────────────────────────────────


class TestUnreachablePeer:
    """All-or-nothing, and released on evidence rather than on inference."""

    def test_a_peer_that_is_already_gone_starts_nothing_anywhere(self, fleet):
        fleet.unreachable.add(PEERS[0])
        plan = plan_for(3)

        record = nr.start(plan, wait=True)

        assert record["status"] == "error"
        assert PEERS[0] in record["error_message"]
        assert local_containers() == []
        assert containers_on(fleet, PEERS[1]) == []

    def test_a_peer_lost_mid_start_leaves_an_orphan_and_no_survivors(self, fleet):
        """The rank nobody could reach is outstanding, not assumed gone.

        Ranks start highest first, so rank 2 comes up on the last peer and
        then that peer's neighbour goes away before rank 1 is created. The
        gang fails; rank 2, which is reachable, is confirmed gone; rank 1,
        which is not, is recorded as an orphan so its GPU and ports stay held.
        """
        plan = plan_for(3)

        # Lose the middle peer the moment the last one has its container: the
        # hook hangs off that node's *own* Docker, which is where a real node
        # going away would be noticed too.
        last = peer_docker(fleet, PEERS[1])
        original_run = last.run_container

        def _lose_the_middle_peer(*args, **kwargs):
            result = original_run(*args, **kwargs)
            fleet.unreachable.add(PEERS[0])
            return result

        with patch.object(last, "run_container", _lose_the_middle_peer):
            record = nr.start(plan, wait=True)

        assert record["status"] == "error"
        assert "rank 1 of 3" in record["error_message"]

        orphans = record["orphans"]
        assert [o["rank"] for o in orphans] == [1]
        assert orphans[0]["node"] == PEERS[0]
        assert orphans[0]["container_name"] == "spark-pulse-dep3-r1-g1"
        assert "could not be reached" in orphans[0]["reason"]

        # Rank 2 was reachable, so it was torn down and confirmed; rank 0 was
        # never created, because rank 1 failed before its turn.
        assert containers_on(fleet, PEERS[1]) == []
        assert local_containers() == []

    def test_a_deployment_with_an_orphan_is_not_deleted(self, fleet):
        plan = plan_for(3)
        nr.start(plan, wait=True)
        fleet.unreachable.add(PEERS[0])

        assert nr.delete_deployment("dep3") is False
        record = nr.get_deployment("dep3")
        assert record is not None
        assert [o["node"] for o in record["orphans"]] == [PEERS[0]]

    def test_an_unreachable_peer_never_reads_as_an_empty_daemon(self, fleet):
        """The property the whole orphan story rests on.

        A node that will not answer must raise, never return "no such
        container". Returning a definite negative is how a rank that is still
        holding a GPU gets confirmed gone on inference.
        """

        service = tools.node_service.NodeServices().for_address(PEERS[0])
        fleet.unreachable.add(PEERS[0])

        with pytest.raises(NodeUnreachable):
            service.get_container_status("anything")
        with pytest.raises(NodeUnreachable):
            service.list_managed_containers()


# ── The fabric, per node ─────────────────────────────────────────────────────
#
# Upstream reads the *head's* interfaces and hands the same ``ETH_IF`` and
# ``IB_IF`` to every node (``launch-cluster.sh`` lines 957-974 build one
# ``get_env_flags`` from globals). That is right only while every Spark is
# cabled identically. Ours come from each node's own registry record, so these
# tests check the per-node path and the two things upstream's ``.env`` carries
# that a bare interface name does not: both RoCE twins, and the mesh settings.


def enroll_fabric(address: str, **fields) -> None:
    """Record a fabric shape on one already-enrolled node."""
    node = next(n for n in tools.node_registry.list_nodes() if n.address == address)
    tools.node_registry.update_node(node.id, **fields)


#: One cable in the outermost QSFP port, both RoCE twins named — the value
#: ``docs/NETWORKING.md`` line 38 prints verbatim.
DIRECT_FIELDS = {
    "ethernet_interface": "enp1s0f1np1",
    "infiniband_interfaces": ("rocep1s0f1", "roceP2p1s0f1"),
    "fabric_mode": "direct",
}

#: The switchless ring: all four ports up, coordination on the 10G link.
MESH_FIELDS = {
    "ethernet_interface": "enP7s7",
    "infiniband_interfaces": (
        "rocep1s0f0",
        "rocep1s0f1",
        "roceP2p1s0f0",
        "roceP2p1s0f1",
    ),
    "fabric_mode": "mesh",
}


class TestFabricEnv:
    def test_both_roce_twins_reach_nccl_ib_hca(self, fleet):
        """The twin rule: one QSFP port, two RoCE devices, name both.

        Each port gets a PCIe 5.0 x4 link, so one device carries about half
        the port's bandwidth (``docs/NETWORKING.md`` lines 15-40). Upstream
        discovers both and joins them; the registry holds both and the plan
        joins them the same way.
        """
        for address in FLEET[:2]:
            enroll_fabric(address, **DIRECT_FIELDS)

        plan = plan_for(2)

        for entry in plan.ranks:
            assert entry["env"]["NCCL_IB_HCA"] == "rocep1s0f1,roceP2p1s0f1"

    def test_a_single_cable_carries_none_of_the_mesh_settings(self, fleet):
        for address in FLEET[:2]:
            enroll_fabric(address, **DIRECT_FIELDS)

        plan = plan_for(2)

        for entry in plan.ranks:
            for key in MESH_NCCL_ENV:
                assert key not in entry["env"]

    def test_a_mesh_carries_all_three_mesh_settings(self, fleet):
        """``autodiscover.sh`` lines 186-190, and NETWORKING.md line 444.

        Two of the three are NVIDIA's own: its ring playbook publishes
        ``NCCL_IB_SUBNET_AWARE_ROUTING=1`` and ``NCCL_NET_PLUGIN=none``
        (https://build.nvidia.com/spark/nccl/three-sparks).
        ``NCCL_IB_MERGE_NICS=0`` is upstream's addition and NVIDIA sets it
        nowhere. They configure NCCL rather than the engine, so every rank
        gets them, and they only make sense where each link pair sits on its
        own subnet.
        """
        size = 3
        for address in FLEET[:size]:
            enroll_fabric(address, **MESH_FIELDS)

        plan = plan_for(size)

        for entry in plan.ranks:
            assert entry["env"]["NCCL_NET_PLUGIN"] == "none"
            assert entry["env"]["NCCL_IB_SUBNET_AWARE_ROUTING"] == "1"
            assert entry["env"]["NCCL_IB_MERGE_NICS"] == "0"
            # Coordination moves off the fabric onto the 10G link, because
            # all four CX7 ports are carrying the ring.
            assert entry["env"]["NCCL_SOCKET_IFNAME"] == "enP7s7"
            assert entry["env"]["NCCL_IB_HCA"] == ",".join(
                MESH_FIELDS["infiniband_interfaces"]
            )

    def test_a_ring_of_four_is_refused_because_nobody_documents_one(self, fleet):
        """NVIDIA's ring is exactly three, and its NCCL launcher says so.

        ``dgx-spark-playbooks/nvidia/nccl/assets/launch.sh`` refuses any other
        count outright, and the Sync cluster assistant routes four nodes to a
        switch. A four-node ring exists only as one community repository that
        needs a patched NCCL, so we do not pretend to configure one.
        """
        for address in FLEET[:4]:
            enroll_fabric(address, **MESH_FIELDS)

        with pytest.raises(nr.NativeRuntimeError) as exc:
            plan_for(4)

        reason = str(exc.value)
        assert "exactly 3 nodes" in reason
        assert "switch" in reason

    def test_four_nodes_behind_a_switch_are_a_single_cable_each(self, fleet):
        """Four nodes are NVIDIA-supported — through a switch, not a ring.

        Each node then has one cable and two ports up, so it reports
        ``direct`` and gets none of the ring's NCCL settings.
        """
        for address in FLEET[:4]:
            enroll_fabric(address, **DIRECT_FIELDS)

        plan = plan_for(4)

        assert plan.node_count == 4
        for entry in plan.ranks:
            assert entry["env"]["NCCL_IB_HCA"] == "rocep1s0f1,roceP2p1s0f1"
            for key in MESH_NCCL_ENV:
                assert key not in entry["env"]

    def test_nodes_that_disagree_about_the_cabling_are_refused(self, fleet):
        """A ring is symmetric: one node in it and one not is not a fabric."""
        enroll_fabric(FLEET[0], **MESH_FIELDS)
        enroll_fabric(FLEET[1], **DIRECT_FIELDS)
        enroll_fabric(FLEET[2], **MESH_FIELDS)

        with pytest.raises(nr.NativeRuntimeError) as exc:
            plan_for(3)

        reason = str(exc.value)
        assert "disagree about how the fabric is cabled" in reason
        assert "direct" in reason and "mesh" in reason

    def test_a_registry_that_records_no_cabling_still_plans(self, fleet):
        """``fabric_mode`` is an observation, and an absent one is not a fault.

        The fixture's peers carry interface names but no mode, which is what a
        hand-entered node looks like. It gets the pinning it asked for and no
        mesh settings, because nothing said it was a mesh.
        """
        plan = plan_for(2)

        for entry in plan.ranks:
            assert "NCCL_NET_PLUGIN" not in entry["env"]


class TestCacheDirectories:
    """Bind sources are created before the container, as upstream does.

    ``launch-cluster.sh`` runs ``mkdir -p`` for every cache directory on the
    head (line 1094) and over SSH on every worker (line 1104). Without it
    docker invents the missing source **owned by root**, which is what the
    runbook's "Troubleshoot model-copy permissions" section is about.
    """

    def test_every_peer_is_asked_to_create_its_mounts_first(self, fleet):
        plan = plan_for(2)

        nr.start(plan, wait=True)

        asked = [
            entry
            for entry in fleet.calls
            if entry["host"] == PEERS[0] and entry["op"] == "ensure_directories"
        ]
        assert asked, "the peer was never asked to create its bind sources"
        made = list(asked[0]["args"][0])
        assert set(plan.rank_plans[1].container.mounts) <= set(made)

        operations = fleet.operations_on(PEERS[0])
        first_mkdir = operations.index("ensure_directories")
        first_run = operations.index("run_container")
        assert first_mkdir < first_run

    def test_the_control_node_creates_its_own_too(self, fleet):
        plan = plan_for(2)

        nr.start(plan, wait=True)

        ensured = mock_docker._get_service().ensured
        assert set(plan.rank_plans[0].container.mounts) <= set(ensured)


# ── The safety property ──────────────────────────────────────────────────────


class TestSizeOneIsUntouched:
    """None of the above may reach a single-node deployment.

    A registry full of peers, an engine with mesh support and the whole
    multi-node apparatus present, and a solo plan still renders exactly what
    it rendered before any of it existed.
    """

    def test_a_solo_plan_reads_no_node_registry_at_all(self, fleet):
        with patch.object(
            tools.node_registry, "list_nodes", side_effect=AssertionError("read")
        ):
            plan = nr.plan("multinode", deployment_id="solo")

        assert plan.node_count == 1
        assert plan.solo is True
        assert plan.nodes == []
        assert plan.rank_plans[0].node == ""

    def test_a_solo_plan_pins_no_fabric_interface(self, fleet):
        plan = nr.plan("multinode", deployment_id="solo")

        env = plan.ranks[0]["env"]
        # Loopback for Gloo, which otherwise resolves the hostname; nothing
        # else, because a single node never touches the fabric.
        assert env["GLOO_SOCKET_IFNAME"] == "lo"
        assert "NCCL_SOCKET_IFNAME" not in env
        assert "NCCL_IB_HCA" not in env
        assert "MN_IF_NAME" not in env

    def test_a_solo_plan_carries_no_warnings(self, fleet):
        plan = nr.plan("multinode", deployment_id="solo")
        assert plan.warnings == []

    def test_naming_one_node_is_still_one_node(self, fleet):
        """``nodes: ["192.168.29.60"]`` is how a run is pinned to a machine.

        It goes down the multi-node path — which it has to, because the
        interface names it pins are that node's — and the warnings that path
        attaches are all about a collective spanning machines. One machine is
        not that, so it collects none of them.
        """
        plan = plan_for(1)

        assert plan.node_count == 1
        assert plan.nodes == [CONTROL]
        assert plan.warnings == []

    def test_a_node_with_no_interface_names_is_not_warned_about_either(self, fleet):
        """The other half of the same block, and the same reason.

        "NCCL will choose a link itself" is a warning about a link NCCL is
        never asked to choose: one rank runs no inter-node collective.
        """
        node = next(
            n for n in tools.node_registry.list_nodes() if n.address == PEERS[0]
        )
        tools.node_registry.update_node(
            node.id, ethernet_interface="", infiniband_interfaces=()
        )

        plan = nr.plan(
            "multinode",
            nodes=[PEERS[0]],
            solo=False,
            params={"tensor_parallel": 1},
            deployment_id="pinned-one",
        )

        assert plan.warnings == []

    def test_two_nodes_are_still_warned_about(self, fleet):
        """The guard is the size, not the shape of the call.

        The same node whose missing interface names say nothing at one rank
        says plenty once a second machine is in the collective.
        """
        node = next(
            n for n in tools.node_registry.list_nodes() if n.address == PEERS[0]
        )
        tools.node_registry.update_node(
            node.id, ethernet_interface="", infiniband_interfaces=()
        )

        plan = plan_for(2)

        assert any("NCCL will choose a link itself" in w for w in plan.warnings)

    def test_a_solo_plan_renders_the_rendezvous_flags_all_the_same(self, fleet):
        plan = nr.plan("multinode", deployment_id="solo")

        assert plan.launch_command.endswith(
            "--nnodes 1 --node-rank 0 --master-addr 127.0.0.1 --master-port 29501"
        )
        assert "--headless" not in plan.launch_command

    def test_a_solo_deploy_touches_no_peer(self, fleet):
        plan = nr.plan("multinode", deployment_id="solo")

        record = nr.start(plan, wait=True)

        assert record["status"] == "running"
        assert local_containers() == ["spark-pulse-solo-r0-g1"]
        assert fleet.hosts_seen() == []


# ── Where rank zero's API is dialled ─────────────────────────────────────────
#
# Rank zero serves the API on its node's host network, and the readiness URL
# said ``127.0.0.1`` whatever that node was. On a real pair a one-node chat
# run placed on the peer therefore stayed ``starting`` for the whole deadline
# and failed naming the image run that held port 8000 on the control node,
# while its own engine answered at the peer's address the entire time.


class TestTheApiIsDialledOnRankZerosNode:
    def peer_plan(self, **overrides: Any):
        return nr.plan(
            "multinode",
            nodes=[PEERS[0]],
            solo=False,
            params={"tensor_parallel": 1},
            deployment_id=overrides.pop("deployment_id", "on-a-peer"),
            **overrides,
        )

    def test_a_solo_plan_is_still_loopback(self, fleet):
        plan = nr.plan("multinode", deployment_id="solo")

        assert plan.readiness_url == f"http://127.0.0.1:{plan.port}/v1/models"

    def test_naming_the_control_node_is_still_loopback(self, fleet):
        plan = plan_for(1)

        assert plan.nodes == [CONTROL]
        assert plan.readiness_url == f"http://127.0.0.1:{plan.port}/v1/models"

    @pytest.mark.parametrize("size", [2, 3, 4])
    def test_a_gang_led_by_the_control_node_is_still_loopback(self, fleet, size):
        plan = plan_for(size)

        assert plan.readiness_url == f"http://127.0.0.1:{plan.port}/v1/models"

    def test_one_node_on_a_peer_is_asked_at_the_peers_address(self, fleet):
        plan = self.peer_plan()

        assert plan.node_count == 1
        assert plan.readiness_url == f"http://{PEERS[0]}:{plan.port}/v1/models"

    def test_a_gang_led_by_a_peer_is_asked_at_that_peers_address(self, fleet):
        plan = nr.plan(
            "multinode",
            nodes=[PEERS[1], PEERS[0]],
            solo=False,
            params={"tensor_parallel": 2},
            deployment_id="peer-led",
        )

        assert plan.readiness_url == f"http://{PEERS[1]}:{plan.port}/v1/models"

    def test_the_wait_probes_the_peer_and_the_record_keeps_the_address(self, fleet):
        plan = self.peer_plan()
        asked: list[str] = []

        def probe(url: str, **_kw: Any) -> bool:
            asked.append(url)
            return True

        with patch.object(docker_lifecycle, "probe_ready", probe):
            record = nr.start(plan, wait=True)

        url = f"http://{PEERS[0]}:{plan.port}/v1/models"
        assert asked == [url]
        assert record["status"] == "running"
        assert record["readiness_url"] == url
        assert tools.readiness.api_host_of(record) == PEERS[0]

    def test_a_status_read_probes_the_peer_too(self, fleet):
        plan = self.peer_plan()
        nr.start(plan, wait=True)
        asked: list[str] = []

        def probe(url: str, **_kw: Any) -> bool:
            asked.append(url)
            return True

        with patch.object(docker_lifecycle, "probe_ready", probe):
            status = nr.status(plan.deployment_id)

        assert asked == [f"http://{PEERS[0]}:{plan.port}/v1/models"]
        assert status["ready"] is True

    def test_the_deadline_names_the_peers_address(self, fleet):
        plan = self.peer_plan()
        nr.start(plan, wait=True)

        message = nr._readiness_deadline_message(nr.rank_services(), plan, 5)

        assert f"within 5s at http://{PEERS[0]}:{plan.port}/v1/models" in message

    def test_a_record_led_by_the_control_node_is_this_machine(self, fleet):
        record = nr.start(plan_for(2), wait=True)

        assert tools.readiness.api_host_of(record) == "127.0.0.1"

    def test_a_record_that_names_no_node_is_this_machine(self, fleet):
        assert tools.readiness.api_host_of({}) == "127.0.0.1"
        assert tools.readiness.api_host_of({"nodes": None, "ranks": []}) == (
            "127.0.0.1"
        )
        # A record written before ranks existed names its nodes only.
        assert tools.readiness.api_host_of({"nodes": [PEERS[0]]}) == PEERS[0]

    def test_an_ipv6_node_is_bracketed(self, fleet):
        assert tools.readiness.api_host("fd00::12") == "[fd00::12]"
        assert tools.readiness.api_host("[fd00::12]") == "[fd00::12]"
        assert tools.readiness.api_host("::1") == "127.0.0.1"


# ── Rank state: three answers, not two, and none of them serial ──────────────
#
# `docs/design/rank-state-transport.md` measured all of this on a real GB10 and found
# two defects at the peer boundary that do not exist on the control node.
# §2.4: `docker inspect` exits 1 both for a container that is not there and
# for a daemon that is not there, so a peer whose Docker had died reported its
# rank as *stopped* — a claim about a container nobody had been able to ask
# about. §2.2: the per-rank probes ran serially, so one silent node cost
# 10.14 s for four ranks where four healthy ones cost 0.13 s, on every poll,
# for as long as the node stayed down.


class TestRankStateIsThreeStates:
    """A daemon that did not answer is not a container that is not there."""

    def test_a_dead_daemon_reports_unknown_rather_than_missing(self, fleet):
        """The distinction the local path has always had, now at every node.

        ``DockerService.get_container_status`` separates ``NotFound`` from
        ``APIError``, so the control node's own rank was always told the
        truth. The peer used to get one exit code for both, and inventing
        "not found" out of it is a claim we have no evidence for. It is the
        same ``DockerService`` on both now, so it cannot answer differently.

        Which node this is about is carried by the rank record rather than by
        the error string; the string is the daemon's own words, which is what
        an operator wants to read.
        """
        service = tools.node_service.NodeServices().for_address(PEERS[0])
        fleet.daemon_down.add(PEERS[0])

        state = service.get_container_status("spark-pulse-anything-r1-g1")

        assert state["status"] == "unknown"
        assert state["running"] is False
        assert "Cannot connect to the Docker daemon" in state["error"]
        # And it must not claim the container is absent, which is the sentence
        # the old code wrote for exactly this case.
        assert "not found" not in state["error"]

    def test_a_live_daemon_still_reports_a_container_that_is_not_there(self, fleet):
        """The other half: ``missing`` has to keep meaning missing."""
        service = tools.node_service.NodeServices().for_address(PEERS[0])

        state = service.get_container_status("spark-pulse-never-existed-r1-g1")

        assert state["status"] == "missing"
        assert state["running"] is False

    def test_the_signal_is_structural_and_costs_no_second_command(self, fleet):
        """What the branch reads, and what it no longer has to guess.

        These two cases used to arrive identically — exit 1 with different
        English — so telling them apart meant a *second* command asking the
        daemon for its server version, and a substring match on the first. The
        answer now carries which it is: a missing container is a value, a
        refusing daemon is a raised failure. One operation either way.
        """
        service = tools.node_service.NodeServices().for_address(PEERS[0])
        fleet.calls.clear()

        gone = service.get_container_status("spark-pulse-never-existed-r1-g1")
        assert gone["status"] == "missing"
        assert fleet.operations_on(PEERS[0]) == ["get_container_status"]

        fleet.calls.clear()
        fleet.daemon_down.add(PEERS[0])
        refused = service.get_container_status("spark-pulse-never-existed-r1-g1")
        assert refused["status"] == "unknown"
        assert fleet.operations_on(PEERS[0]) == ["get_container_status"]

    def test_a_healthy_rank_costs_no_extra_round_trip(self, fleet):
        """The daemon probe runs on the failure path and nowhere else."""
        nr.start(plan_for(2), wait=True)
        fleet.calls.clear()

        nr.status("dep2")

        # One question, carrying the state and the container id together.
        assert fleet.operations_on(PEERS[0]) == ["get_container_status"]
        asked = [c["args"] for c in fleet.calls if c["host"] == PEERS[0]]
        assert asked == [("spark-pulse-dep2-r1-g1",)]

    def test_a_rank_whose_daemon_died_reads_unknown_not_stopped(self, fleet):
        """End to end, through the endpoint's own code path."""
        nr.start(plan_for(3), wait=True)
        fleet.daemon_down.add(PEERS[0])

        live = nr.status("dep3")

        by_rank = {r["rank"]: r for r in live["ranks"]}
        assert by_rank[1]["node"] == PEERS[0]
        assert by_rank[1]["container"]["status"] == "unknown"
        # The ranks we could ask about are unaffected.
        assert by_rank[0]["container"]["status"] == "running"
        assert by_rank[2]["container"]["status"] == "running"

    def test_a_dead_daemon_does_not_release_the_ports_an_orphan_holds(self, fleet):
        """The expensive direction, and the reason this is not cosmetic.

        ``sweep_orphans`` frees an orphan's ports on ``status == "missing"``
        alone. Reporting a node we could not ask as "missing" hands those
        ports out again while a rank may still be running on them — the exact
        failure the orphan record exists to prevent.
        """
        record = nr.start(plan_for(3), wait=True)
        held = {record["port"], record["rendezvous_port"]}

        # Rank 1's node goes away mid-teardown, so its rank is outstanding.
        fleet.unreachable.add(PEERS[0])
        nr.stop_deployment("dep3")
        assert [o["node"] for o in nr.get_deployment("dep3")["orphans"]] == [PEERS[0]]
        assert held <= set(nr._ports_in_use()[PEERS[0]])

        # The node comes back and its container really is gone — but its
        # Docker daemon is not answering, so we cannot know that, and the
        # whole point is that we do not guess.
        fleet.unreachable.discard(PEERS[0])
        peer_docker(fleet, PEERS[0]).client.containers._containers.clear()
        fleet.daemon_down.add(PEERS[0])

        assert nr.sweep_orphans("dep3") == 0
        assert [o["node"] for o in nr.get_deployment("dep3")["orphans"]] == [PEERS[0]]
        assert held <= set(nr._ports_in_use()[PEERS[0]])

        # Once a daemon answers, the same absence becomes evidence and the
        # ports are released — on evidence, which is the only way they ever
        # should be.
        fleet.daemon_down.discard(PEERS[0])

        assert nr.sweep_orphans("dep3") == 1
        assert nr.get_deployment("dep3")["orphans"] == []
        assert not (held & set(nr._ports_in_use().get(PEERS[0], {})))

    def test_a_teardown_against_a_dead_daemon_leaves_an_orphan(self, fleet):
        """Stopping a rank we cannot confirm gone must not read as success."""
        nr.start(plan_for(3), wait=True)
        fleet.daemon_down.add(PEERS[0])

        # The confirmation window is shortened only so the test does not sit
        # through it: the point is that it expires without evidence, not how
        # long it waits for some.
        with patch.object(docker_state, "CONFIRM_GONE_TIMEOUT", 0.05):
            nr.stop_deployment("dep3")

        orphans = nr.get_deployment("dep3")["orphans"]
        assert [o["node"] for o in orphans] == [PEERS[0]]
        assert [o["rank"] for o in orphans] == [1]


class TestOneSilentRankDoesNotStallTheRest:
    """§2.2: the serial comprehension charged the request for every timeout."""

    def test_the_silent_ranks_cost_one_timeout_between_them(self, fleet):
        """Three silent peers cost one stall, not three.

        The simulated transport answers instantly, so the stall is injected
        here: every peer's Docker sleeps and then the node is declared
        unreachable, which is what a real deadline expiring produces. Serially
        that is three sleeps; the assertion is that it is nearer one.
        """
        nr.start(plan_for(4), wait=True)
        stall = 0.4

        def _silent(*_args, **_kwargs):
            time.sleep(stall)
            raise NodeUnreachable(PEERS[0])

        patches = [
            patch.object(peer_docker(fleet, host), "get_container_status", _silent)
            for host in PEERS
        ]
        with patches[0], patches[1], patches[2]:
            began = time.monotonic()
            live = nr.status("dep4")
            elapsed = time.monotonic() - began

        assert live is not None
        assert elapsed < stall * 2, (
            f"three silent ranks took {elapsed:.2f}s; serially they would take "
            f"{stall * 3:.2f}s, which is the defect"
        )

    def test_a_silent_rank_comes_back_unknown_and_the_endpoint_still_answers(
        self, fleet
    ):
        """A dead node marks its own rank; it does not fail the request."""
        nr.start(plan_for(4), wait=True)
        fleet.unreachable.add(PEERS[1])

        live = nr.status("dep4")

        assert live is not None
        by_rank = {r["rank"]: r for r in live["ranks"]}
        assert by_rank[2]["node"] == PEERS[1]
        assert by_rank[2]["container"]["status"] == "unknown"
        assert by_rank[2]["container"]["running"] is False
        assert by_rank[0]["container"]["status"] == "running"
        assert by_rank[1]["container"]["status"] == "running"
        assert by_rank[3]["container"]["status"] == "running"

    def test_the_probe_timeout_is_a_liveness_timeout_not_a_work_one(self):
        """A node that is up answers in tens of milliseconds (28.7 ms measured).

        Ten seconds of ssh's ``ConnectTimeout`` is therefore only ever spent
        on a node that was never going to answer — and it was spent on every
        poll, indefinitely.
        """
        assert 1 <= tools.node_service.STATUS_PROBE_TIMEOUT < 10

    def test_ranks_come_back_in_rank_order(self, fleet):
        """``status`` reports rank zero as *the* container, so order matters."""
        nr.start(plan_for(4), wait=True)

        live = nr.status("dep4")

        assert [r["rank"] for r in live["ranks"]] == [0, 1, 2, 3]
        assert live["container"] is live["ranks"][0]["container"]


class TestConcurrencyStaysUnderTheSessionCeiling:
    """§1.2: OpenSSH refuses the eleventh session *per connection*."""

    def test_the_bound_is_below_the_maxsessions_cliff(self):
        """Ten is the default, and crossing it is a cliff rather than a slope.

        The eleventh concurrent session on one connection is refused, ssh
        falls back to a full handshake and logs ``ControlSocket ... already
        exists, disabling multiplexing``, after which that connection stops
        multiplexing for as long as it stays saturated: 59 ms at ten
        concurrent inspects, 575 ms at twelve, measured on a GB10.
        """
        assert nr.RANK_STATUS_MAX_WORKERS < 10
        # And large enough that the biggest topology this hardware has a
        # published arrangement for is still probed in a single wave.
        assert nr.RANK_STATUS_MAX_WORKERS >= MAX_CLUSTER_NODES

    def test_no_more_probes_are_in_flight_than_the_bound_allows(self):
        """Charged as a total, because the SSH limit is per connection.

        The entries here name different nodes, but the bound is asserted
        globally: it has to hold in the case this code does not otherwise
        prevent — every rank of a deployment landing on one machine — because
        that is when all of these become sessions on a single connection.
        """
        entries = [
            {"rank": index, "node": f"10.9.0.{index}", "container_name": f"c{index}"}
            for index in range(nr.RANK_STATUS_MAX_WORKERS * 3)
        ]
        lock = threading.Lock()
        state = {"in_flight": 0, "peak": 0}

        class _CountingService:
            def get_container_status(self, name):
                with lock:
                    state["in_flight"] += 1
                    state["peak"] = max(state["peak"], state["in_flight"])
                time.sleep(0.02)
                with lock:
                    state["in_flight"] -= 1
                return {"status": "running", "running": True, "state": {}}

        ranks = nr._gather_rank_statuses(lambda node: _CountingService(), entries)

        assert state["peak"] <= nr.RANK_STATUS_MAX_WORKERS
        assert state["peak"] > 1, "nothing overlapped, so the bound proves nothing"
        assert [r["rank"] for r in ranks] == [e["rank"] for e in entries]

    def test_a_single_rank_is_not_handed_to_a_thread_pool(self, fleet):
        """The solo case stays exactly as cheap as it was."""
        nr.start(nr.plan("multinode", deployment_id="solo"), wait=True)

        with patch.object(
            docker_lifecycle, "ThreadPoolExecutor", side_effect=AssertionError("pooled")
        ):
            live = nr.status("solo")

        assert [r["rank"] for r in live["ranks"]] == [0]


# ── llama.cpp over RPC ───────────────────────────────────────────────────────


class TestLlamaCppSpansNodesOverRpc:
    """The third multi-node shape, and the one with no rendezvous at all.

    Everything here is about a *plan*: what each rank is handed, which ports
    are booked, and which rank the readiness probe is pointed at. Whether a
    ``ggml-rpc-server`` on another Spark answers the head is not something
    simulation can witness, and nothing below pretends it is.
    """

    def plan(self, size: int = 2, **overrides: Any):
        return nr.plan(
            "multinode-llama-rpc",
            nodes=FLEET[:size],
            solo=False,
            variant=overrides.pop("variant", "prism"),
            deployment_id=overrides.pop("deployment_id", f"rpc{size}"),
            **overrides,
        )

    def test_the_head_serves_and_every_worker_runs_the_rpc_server(self, fleet):
        plan = self.plan()

        head, worker = plan.ranks
        # ``-m``, not ``-hf``: the simulated node holds the GGUF, so the
        # control plane hands the head the file it already has rather than
        # letting llama-server fetch a second copy of it.
        assert head["command"].startswith("llama-server --metrics -m ")
        assert ".gguf --host 0.0.0.0" in head["command"]
        assert plan.model_source == "hf-cache"
        assert f"--rpc {FABRIC[PEERS[0]][0]}:50052" in head["command"]
        assert worker["command"] == "ggml-rpc-server -H 0.0.0.0 -p 50052"
        assert [r["node_rank"] for r in plan.ranks] == [0, 1]
        assert [r.node for r in plan.rank_plans] == [CONTROL, PEERS[0]]
        assert plan.rank_plans[0].is_head is True

    def test_the_head_dials_the_worker_over_the_fabric_the_registry_verified(
        self, fleet
    ):
        """The one launch address that is not the registered one.

        RPC carries every activation tensor, and the registered address on a
        Spark is usually the management NIC. The worker is still *named* — and
        reached, and deployed to — at the address the deploy named; only the
        wire the head dials is the fabric's.
        """
        plan = self.plan()
        fabric = FABRIC[PEERS[0]][0]

        assert f"--rpc {fabric}:50052" in plan.launch_command
        assert PEERS[0] not in plan.launch_command
        assert plan.rank_plans[1].host == PEERS[0]
        assert plan.rank_plans[1].node == PEERS[0]

    def test_the_head_rank_reports_every_endpoint_and_why_that_address(self, fleet):
        plan = self.plan()

        assert plan.rank_plans[0].rpc_endpoints == [
            {
                "node": PEERS[0],
                "address": FABRIC[PEERS[0]][0],
                "port": 50052,
                "via_fabric": True,
                "reason": plan.rank_plans[0].rpc_endpoints[0]["reason"],
            }
        ]
        assert "ConnectX fabric" in plan.rank_plans[0].rpc_endpoints[0]["reason"]
        # Only the head dials anybody, so only the head carries a list.
        assert plan.rank_plans[1].rpc_endpoints == []
        assert not [w for w in plan.warnings if "RPC traffic" in w]

    def test_a_worker_with_no_verified_fabric_falls_back_and_the_plan_warns(
        self, fleet
    ):
        """No apply, no fabric address, no guess: the registered address, and
        a warning that says what to run rather than leaving an operator to
        read the rate."""
        node = next(
            n for n in tools.node_registry.list_nodes() if n.address == PEERS[0]
        )
        tools.node_registry.update_node(node.id, fabric_addresses=[])

        plan = self.plan(deployment_id="rpc-nofabric")

        assert f"--rpc {PEERS[0]}:50052" in plan.launch_command
        endpoint = plan.rank_plans[0].rpc_endpoints[0]
        assert endpoint["via_fabric"] is False
        assert "no verified fabric address is recorded" in endpoint["reason"]
        warning = next(w for w in plan.warnings if "RPC traffic" in w)
        assert PEERS[0] in warning
        assert "fabric apply from Fleet" in warning

    def test_a_worker_on_another_cable_than_the_head_falls_back_too(self, fleet):
        """A fabric address that shares no /24 with the head's is a cable
        that does not run between these two machines."""
        node = next(
            n for n in tools.node_registry.list_nodes() if n.address == PEERS[0]
        )
        tools.node_registry.update_node(node.id, fabric_addresses=["192.168.197.12"])

        plan = self.plan(deployment_id="rpc-othercable")

        assert f"--rpc {PEERS[0]}:50052" in plan.launch_command
        assert (
            "no cable runs between them"
            in plan.rank_plans[0].rpc_endpoints[0]["reason"]
        )

    def test_the_ports_booked_are_the_api_port_and_the_workers_rpc_port(self, fleet):
        plan = self.plan()

        assert plan.port == 8080
        assert plan.rpc_port == 50052
        # No rendezvous exists to book: llama.cpp forms none.
        assert plan.rendezvous_port is None

    def test_a_solo_plan_books_no_rpc_port_because_no_worker_binds_one(self, fleet):
        plan = nr.plan("multinode-llama-rpc", variant="prism", deployment_id="rpc-solo")

        assert plan.node_count == 1
        assert plan.rpc_port is None
        assert "--rpc" not in plan.launch_command

    def test_readiness_is_rank_zeros_api_port_and_no_worker_answers_one(self, fleet):
        """A worker serves no HTTP, which is the same shape a headless vLLM
        worker has: one readiness URL for the gang, rank zero's."""
        plan = self.plan()

        assert plan.readiness_path == "/health"
        assert plan.readiness_url == f"http://127.0.0.1:{plan.port}/health"
        assert plan.metrics_path == "/metrics"

    def test_only_rank_zero_publishes_a_port_on_the_host_network(self, fleet):
        """The engine's container is on the host network, so every port the
        launch binds is already the node's own — publishing one would be
        Docker binding it a second time."""
        plan = self.plan()

        assert plan.rank_plans[0].container.network_host is True
        assert all(not r.container.port_mappings for r in plan.rank_plans)

    def test_the_gang_starts_workers_first_so_the_head_can_connect(self, fleet):
        """The head opens a TCP connection to each worker at load time and
        fails if nothing is listening, so the order is not a preference here.
        It is the order the runtime already used for the rendezvous engines:
        every container created first, then workers launched, rank zero last.
        """
        plan = self.plan()

        assert [r.rank for r in plan.start_order()] == [1, 0]
        assert [r.rank for r in plan.teardown_order()] == [0, 1]

        nr.start(plan, wait=True)

        kinds = [
            "run" if entry["op"] == "run_container" else "launch"
            for entry in fleet.calls
            if entry["op"] == "run_container" or _is_launch(entry)
        ]
        assert kinds == ["run", "launch"]
        assert containers_on(fleet, PEERS[0]) == ["spark-pulse-rpc2-r1-g1"]
        assert local_containers() == ["spark-pulse-rpc2-r0-g1"]

    def test_the_head_is_held_back_until_every_worker_answers_on_its_port(self, fleet):
        """Launched after is not the same as launched when it is listening.

        On the real pair the two started in the same second, the head dialled
        0.27s later, every endpoint refused — and llama.cpp carried on with
        the model on one GPU. So the head waits for the evidence, and the
        evidence is a TCP connect to the worker's *registered* address: the
        control plane is always able to reach that one.
        """
        plan = self.plan(deployment_id="rpc-gate")
        launched: list[int] = []
        asked: list[tuple[str, int]] = []
        seen_while_asking: list[list[int]] = []

        def probe(address: str, port: int) -> bool:
            asked.append((address, port))
            seen_while_asking.append(list(launched))
            return len(asked) >= 3

        with (
            patch.object(docker_lifecycle, "rpc_listening", probe),
            patch.object(docker_lifecycle, "RPC_READY_INTERVAL", 0),
            patch.object(
                docker_lifecycle,
                "_launch_rank",
                lambda d, p, r: launched.append(r.rank),
            ),
        ):
            nr.start(plan, wait=True)

        assert asked == [(PEERS[0], 50052)] * 3
        # The worker had launched; the head had not, for as long as the port
        # said nothing — and it went last, once it did.
        assert seen_while_asking == [[1], [1], [1]]
        assert launched == [1, 0]

    def test_a_worker_that_never_listens_fails_the_deploy_and_names_itself(self, fleet):
        """Not a warning and not a slow start: a head launched against a
        worker that is not there is a run on one machine that reports two."""
        plan = self.plan(deployment_id="rpc-deaf")
        launched: list[int] = []
        real_launch = nr._launch_rank

        def launch(docker: Any, plan_obj: Any, rank_plan: Any) -> None:
            launched.append(rank_plan.rank)
            real_launch(docker, plan_obj, rank_plan)

        with (
            patch.object(docker_lifecycle, "rpc_listening", lambda *_a: False),
            patch.object(docker_lifecycle, "RPC_READY_TIMEOUT", 0),
            patch.object(docker_lifecycle, "_launch_rank", launch),
        ):
            record = nr.start(plan, wait=True)

        assert record["status"] == "error"
        message = record["error_message"]
        assert PEERS[0] in message
        assert "did not accept a connection on RPC port 50052" in message
        # The worker launched, the head never did, and nothing was left behind.
        assert launched == [1]
        assert local_containers() == []

    def test_a_worker_whose_container_died_fails_without_waiting_it_out(self, fleet):
        """A container that has exited will not open a port. Sitting out the
        deadline for it tells an operator nothing the logs do not."""
        plan = self.plan(deployment_id="rpc-dead")
        docker = peer_docker(fleet, PEERS[0])

        def probe(*_a: Any) -> bool:
            for container in docker.list_managed_containers():
                docker.stop_container(container.name)
            return False

        with patch.object(docker_lifecycle, "rpc_listening", probe):
            record = nr.start(plan, wait=True)

        assert record["status"] == "error"
        assert "exited before it began serving RPC on port 50052" in (
            record["error_message"]
        )

    def test_a_rendezvous_engine_is_not_gated_on_a_port_it_never_binds(self, fleet):
        """vLLM's workers bind nothing; the plan books no rpc_port, so there
        is nothing to wait for and nobody is asked."""
        plan = plan_for(2, deployment_id="rpc-none")
        asked: list[Any] = []

        with patch.object(
            docker_lifecycle, "rpc_listening", lambda *a: asked.append(a) or True
        ):
            nr.start(plan, wait=True)

        assert plan.rpc_port is None
        assert asked == []

    def test_the_default_variant_is_still_refused_above_one_node(self, fleet):
        """Nothing about ``llama-cpp/default`` changed: it declares
        cluster: false, and a plan says so before anything is rendered."""
        with pytest.raises(nr.NativeRuntimeError, match="cluster: false"):
            self.plan(variant="default")

    def test_the_launch_is_not_refused_for_stating_no_parallelism(self, fleet):
        """The capacity check reads -tp/-pp/-dp off the command. There is no
        such flag here — the shape is the --rpc list — so a check that read
        this command would see one GPU on two nodes and refuse a correct
        deploy."""
        plan = self.plan()

        assert "-tp" not in plan.launch_command
        assert plan.node_count == 2
