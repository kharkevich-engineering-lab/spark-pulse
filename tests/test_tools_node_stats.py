"""What every node is doing, asked of every node the same way.

The monitoring page ran `nvidia-smi`, `free` and `df` in the control plane's
own process and showed the answers. On one machine that reads as "the
cluster". On four it is one Spark out of four, and nothing on the page says
which — there was no node parameter anywhere in the chain to say it with.

What these hold is the part that makes the new answer trustworthy rather than
merely wider:

* a node that cannot be asked is a row that says so, not a row that is missing
  — a missing row and an idle machine look identical on a page;
* an absent measurement stays absent, because a GB10 reports `[N/A]` for GPU
  memory and a zero there draws an empty bar for a full machine;
* whether a GPU process is *ours* is decided from the container the node
  reports and the containers this control plane started — each half asked of
  the side that has it.
"""

from __future__ import annotations

import pytest

from spark_pulse import tools
from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import helper_pb2 as helper_pb
from spark_pulse.tools import node_stats
from spark_pulse.tools.labels import DEPLOYMENT_LABEL


class FakeService:
    """One node's answers, with the two failure modes a real one has."""

    def __init__(self, stats=None, containers=None, error=None):
        self._stats = stats if stats is not None else pb.NodeStats()
        self._containers = containers or []
        self._error = error
        self.stopped: list[str] = []
        self.terminated: list[tuple[int, bool]] = []

    def get_node_stats(self):
        if self._error:
            raise self._error
        return self._stats

    def list_managed_containers(self, labels=None):
        return self._containers

    def stop_container(self, name, timeout=30):
        self.stopped.append(name)
        return True

    def terminate_process(self, pid, force=False):
        self.terminated.append((int(pid), bool(force)))
        return pb.ProcessTermination(terminated=True)


class FakeContainer:
    def __init__(self, id_: str, name: str, deployment: str = ""):
        self.id = id_
        self.name = name
        self.labels = {DEPLOYMENT_LABEL: deployment} if deployment else {}


def spark_stats() -> pb.NodeStats:
    """A GB10's answer: no per-GPU memory, because the pool is unified."""
    stats = pb.NodeStats(
        cpu_count=20,
        memory=pb.MemoryStat(
            total_bytes=130 * node_stats.MIB * 1024,
            used_bytes=26 * node_stats.MIB * 1024,
            available_bytes=104 * node_stats.MIB * 1024,
        ),
    )
    gpu = stats.gpus.add()
    gpu.index = 0
    gpu.name = "NVIDIA GB10"
    gpu.uuid = "GPU-abc"
    gpu.utilization_percent = 12.0
    disk = stats.disks.add()
    disk.mount = "/"
    disk.total_bytes = 1000
    disk.used_bytes = 250
    disk.free_bytes = 750
    return stats


def services_for(service):
    """A resolver that answers with ``service`` for any node."""
    return lambda _node: service


# ── One node ─────────────────────────────────────────────────────────────────


class TestOneNode:
    def test_the_cpu_readings_pass_on_and_an_unknown_one_is_none(self):
        stats = spark_stats()
        stats.load_average_1m = 1.25
        stats.cpu_percent = 5.04
        stats.cpu_busiest_core_percent = 100.0
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert (block["cpu_percent"], block["cpu_busiest_core_percent"]) == (5.0, 100.0)
        assert block["load_average_1m"] == 1.25 and block["cpu_count"] == 20

    def test_a_node_that_sent_no_memory_or_core_count_is_unknown_not_zero(self):
        stats = spark_stats()
        stats.ClearField("memory")
        stats.ClearField("cpu_count")
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["reachable"] is True
        assert block["cpu"] is None
        assert block["cpu_count"] is None

    def test_a_node_that_cannot_be_asked_says_neither_figure(self):
        class Down:
            def get_node_stats(self):
                raise RuntimeError("no route")

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(Down())
        )
        assert block["reachable"] is False
        assert block["cpu"] is None and block["cpu_count"] is None

    def test_the_hottest_sensor_passes_on_with_its_name_and_is_none_when_unread(self):
        stats = spark_stats()
        stats.hottest_sensor_celsius = 71.04
        stats.hottest_sensor_name = "acpitz (thermal_zone3)"
        resolver = services_for(FakeService(stats))
        block = node_stats.for_node(tools.node_service.control_node(), resolver)
        assert block["hottest_sensor"] == {
            "celsius": 71.0,
            "name": "acpitz (thermal_zone3)",
        }
        none = node_stats.for_node(
            tools.node_service.control_node(),
            services_for(FakeService(spark_stats())),
        )
        assert none["hottest_sensor"] is None

    def test_an_agent_without_the_fields_gives_none_not_zero(self):
        block = node_stats.for_node(
            tools.node_service.control_node(),
            services_for(FakeService(spark_stats())),
        )
        assert block["cpu_percent"] is None
        assert block["cpu_busiest_core_percent"] is None
        assert block["load_average_1m"] is None

    def test_a_cpu_at_zero_is_zero(self):
        stats = spark_stats()
        stats.cpu_percent = 0.0
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["cpu_percent"] == 0.0

    def test_an_absent_gpu_measurement_stays_absent(self):
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(spark_stats()))
        )

        gpu = block["gpu"][0]
        assert gpu["memory_supported"] is False
        assert gpu["memory_total"] == 0
        assert gpu["temperature"] is None, "no reading is not a zero reading"
        assert gpu["utilization"] == 12.0

    def test_a_mac_reports_its_working_set_pressure_and_gpu_time(self):
        gib = 1024 * node_stats.MIB
        stats = pb.NodeStats(
            memory=pb.MemoryStat(
                total_bytes=16 * gib, used_bytes=6 * gib, available_bytes=10 * gib
            ),
            mac_pressure=pb.MacPressure(
                level=2, wired_bytes=2 * gib, compressed_bytes=gib, swap_used_bytes=0
            ),
            gpu_source="iokit",
        )
        gpu = stats.gpus.add()
        gpu.name = "Apple M6"
        gpu.memory_used_bytes = gib
        gpu.working_set_bytes = 12 * gib
        gpu.wired_limit_mb = 0
        process = stats.processes.add()
        process.pid, process.name, process.gpu_percent = 7, "llama-server", 41.5
        service = FakeService(stats)

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(service)
        )
        assert block["mac_pressure"] == {
            "level": "warning",
            "available_percent": None,
            "wired": 2048,
            "compressed": 1024,
            "swap_used": 0,
        }
        assert block["gpu"][0]["memory_supported"] is False
        assert block["gpu"][0]["working_set"] == 12 * 1024
        assert block["gpu"][0]["working_set_used"] == 1024
        assert block["gpu"][0]["wired_limit_mb"] == 0
        assert block["processes"][0]["gpu_percent"] == 41.5
        # The pool a run is fitted into is what the GPU may use of the host's.
        memory = node_stats.node_memory(service)
        assert memory.model == node_stats.MEMORY_UNIFIED
        assert memory.total_bytes == 12 * gib

    def test_what_a_mac_could_not_read_is_unknown_not_zero(self):
        stats = pb.NodeStats(mac_pressure=pb.MacPressure(wired_bytes=node_stats.MIB))
        stats.gpus.add().working_set_bytes = node_stats.MIB
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["mac_pressure"]["level"] == "unknown"
        assert block["mac_pressure"]["swap_used"] is None
        assert block["mac_pressure"]["wired"] == 1
        assert block["gpu"][0]["working_set_used"] is None

    def test_a_linux_node_reports_none_of_a_macs_readings(self):
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(spark_stats()))
        )
        assert block["mac_pressure"] is None
        assert block["gpu"][0]["working_set"] is None
        assert block["gpu"][0]["wired_limit_mb"] is None

    def test_the_reader_that_answered_passes_through(self):
        stats = spark_stats()
        stats.gpu_source = "nvml"
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["gpu_source"] == "nvml"

    def test_why_the_sensor_did_not_answer_is_a_detail_not_a_warning(self):
        stats = spark_stats()
        stats.gpu_source = "nvidia-smi"
        stats.gpu_source_detail = "the GPU sensor is not beside the agent"
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["gpu_source_detail"] == "the GPU sensor is not beside the agent"
        assert block["unavailable"] == []

    def test_a_simulated_gpu_with_a_power_limit_reports_it(self):
        from spark_pulse.mock import profiles

        from spark_pulse.mock.docker import MockDockerClient, MockDockerService

        service = MockDockerService(MockDockerClient())
        profiles.use(service.address, profiles.WORKSTATION)
        try:
            gpu = service.get_node_stats().gpus[0]
        finally:
            profiles.reset()
        assert gpu.HasField("power_limit_watts")
        assert gpu.power_limit_watts == 170.0
        assert gpu.HasField("power_watts")

    def test_the_nvml_fields_pass_through_and_absent_stays_none(self):
        stats = spark_stats()
        gpu = stats.gpus[0]
        gpu.graphics_clock_mhz = 2405
        gpu.graphics_clock_max_mhz = 3003
        gpu.performance_state = "P0"
        gpu.energy_millijoules = 50_648_483_783
        gpu.driver_version = "580.159.03"
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        out = block["gpu"][0]
        assert out["graphics_clock_mhz"] == 2405
        assert out["graphics_clock_max_mhz"] == 3003
        assert out["performance_state"] == "P0"
        assert out["energy_millijoules"] == 50_648_483_783
        assert out["driver_version"] == "580.159.03"
        # Not supported is absent, not zero.
        assert out["mem_clock_mhz"] is None
        assert out["ecc_corrected"] is None
        assert out["pcie_gen"] is None
        assert out["throttle_reasons"] is None, "not measured"

    def test_throttle_reasons_keep_empty_apart_from_absent(self):
        stats = spark_stats()
        stats.gpus[0].throttle_reasons.SetInParent()
        second = stats.gpus.add()
        second.index = 1
        second.throttle_reasons.active.extend(["idle", "sw_power_cap"])
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )
        assert block["gpu"][0]["throttle_reasons"] == []
        assert block["gpu"][1]["throttle_reasons"] == ["idle", "sw_power_cap"]
        assert block["gpu"][0]["throttle_faults"] == []
        assert block["gpu"][1]["throttle_faults"] == ["power_cap"]

    def test_unmeasured_throttle_has_no_faults_either(self):
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(spark_stats()))
        )
        assert block["gpu"][0]["throttle_faults"] is None

    @pytest.mark.parametrize(
        "reasons, faults",
        [
            ([], []),
            (["idle"], []),
            (["idle", "sync_boost", "applications_clocks_setting"], []),
            (["display_clock_setting", "something_new"], []),
            (["sw_power_cap"], ["power_cap"]),
            (["hw_thermal_slowdown", "sw_thermal_slowdown"], ["thermal"]),
            (
                ["hw_slowdown", "hw_power_brake_slowdown", "sw_thermal_slowdown"],
                ["thermal", "power_brake", "hw_slowdown"],
            ),
        ],
    )
    def test_idle_and_settings_are_never_faults(self, reasons, faults):
        assert node_stats.throttle_faults(reasons) == faults

    def test_the_memory_route_returns_the_gpu_fields_and_source(self):
        from fastapi.testclient import TestClient

        from spark_pulse.app import create_app

        body = TestClient(create_app()).get("/api/memory").json()
        block = body["nodes"][0]
        assert block["gpu_source"] == "nvml"
        gpu = block["gpu"][0]
        assert gpu["graphics_clock_mhz"] == 2405
        assert gpu["graphics_clock_max_mhz"] == 3003
        assert gpu["performance_state"] == "P0"
        assert gpu["throttle_reasons"] == []
        assert gpu["throttle_faults"] == []
        # A GB10 has no memory clock, ECC or PCIe link: null, not zero.
        for absent in ("mem_clock_mhz", "ecc_corrected", "ecc_uncorrected", "pcie_gen"):
            assert gpu[absent] is None

    def test_throttle_reasons_survive_the_wire_empty_or_absent(self):
        measured = pb.GpuStat(throttle_reasons=helper_pb.ThrottleReasons())
        unmeasured = pb.GpuStat()
        assert pb.GpuStat.FromString(measured.SerializeToString()).HasField(
            "throttle_reasons"
        )
        assert not pb.GpuStat.FromString(unmeasured.SerializeToString()).HasField(
            "throttle_reasons"
        )

    def test_the_simulated_spark_reports_the_gb10_subset(self):
        from spark_pulse.mock.docker import MockDockerClient, MockDockerService

        gpu = MockDockerService(MockDockerClient()).get_node_stats().gpus[0]
        for field in (
            "graphics_clock_mhz",
            "graphics_clock_max_mhz",
            "sm_clock_mhz",
            "sm_clock_max_mhz",
            "video_clock_mhz",
            "video_clock_max_mhz",
            "performance_state",
            "energy_millijoules",
            "throttle_reasons",
            "driver_version",
            "cuda_driver_version",
        ):
            assert gpu.HasField(field), field
        assert list(gpu.throttle_reasons.active) == []
        for field in (
            "mem_clock_mhz",
            "mem_clock_max_mhz",
            "ecc_corrected",
            "ecc_uncorrected",
            "pcie_gen",
            "pcie_width",
            "power_limit_watts",
        ):
            assert not gpu.HasField(field), field

    def test_no_source_is_none_not_a_guess(self):
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(spark_stats()))
        )
        assert block["gpu_source"] is None

    def test_a_gpu_that_does_report_memory_reports_it_in_megabytes(self):
        stats = spark_stats()
        stats.gpus[0].memory_total_bytes = 81920 * node_stats.MIB
        stats.gpus[0].memory_used_bytes = 1024 * node_stats.MIB

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )

        assert block["gpu"][0]["memory_supported"] is True
        assert block["gpu"][0]["memory_total"] == 81920
        assert block["gpu"][0]["memory_used"] == 1024

    def test_host_memory_is_megabytes_and_disks_stay_bytes(self):
        """`free -m` and `df -B1`, which is what the page already reads."""
        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(spark_stats()))
        )

        assert block["cpu"]["total"] == 130 * 1024
        assert block["disk"][0]["total"] == 1000
        assert block["disk"][0]["usage_percent"] == 25.0

    def test_a_node_that_cannot_be_asked_is_a_row_that_says_so(self):
        def _refuse(_node):
            raise RuntimeError("10.0.0.2 has no enrolled agent")

        block = node_stats.for_node(tools.node_service.peer_node("10.0.0.2"), _refuse)

        assert block["reachable"] is False
        assert "no enrolled agent" in block["error"]
        assert block["gpu"] == [] and block["processes"] == []

    def test_what_the_node_could_not_read_is_carried_through(self):
        """A node with no driver still answers, and says why it has no GPUs."""
        stats = pb.NodeStats(unavailable=["GPUs: nvidia-smi could not be run"])

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(FakeService(stats))
        )

        assert block["reachable"] is True
        assert "nvidia-smi" in block["unavailable"][0]


class TestWhoHoldsTheGpu:
    def _with_process(self, container_id: str = "abc123abc123"):
        stats = spark_stats()
        process = stats.processes.add()
        process.pid = 4242
        process.name = "VLLM::EngineCore"
        process.used_memory_bytes = 900 * node_stats.MIB
        process.container_id = container_id
        return stats

    def test_a_process_is_attributed_to_the_nodes_one_gpu(self):
        service = FakeService(self._with_process())

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(service)
        )

        assert block["processes"][0]["gpu_uuid"] == "GPU-abc"

    def test_a_process_on_a_multi_gpu_node_is_not_guessed_onto_gpu_zero(self):
        """``GpuProcess`` carries no GPU identity of its own (see
        ``node_stats._process_gpu_uuid``), so with more than one GPU on the
        node there is no way to say which one actually holds this process —
        reporting ``gpus[0]`` regardless would put a process running on GPU 1
        onto GPU 0's card, which is a wrong answer, not a partial one."""
        stats = self._with_process()
        second = stats.gpus.add()
        second.index = 1
        second.name = "NVIDIA GB10"
        second.uuid = "GPU-def"
        service = FakeService(stats)

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(service)
        )

        assert len(block["gpu"]) == 2
        assert block["processes"][0]["gpu_uuid"] == ""

    def test_a_process_in_a_container_we_started_names_its_deployment(self):
        service = FakeService(
            self._with_process(),
            [FakeContainer("abc123abc123def", "spark-pulse-d1-r0-g1", "d1")],
        )

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(service)
        )

        process = block["processes"][0]
        assert process["is_tracked"] is True
        assert process["deployment"] == "d1"
        assert process["container_name"] == "spark-pulse-d1-r0-g1"
        assert process["used_memory"] == 900

    def test_a_process_in_a_container_we_did_not_start_is_untracked(self):
        """Not ours is a real answer. The old check walked /proc from a pid
        the records no longer carry, so *everything* came back untracked."""
        service = FakeService(self._with_process("999999999999"), [])

        block = node_stats.for_node(
            tools.node_service.control_node(), services_for(service)
        )

        assert block["processes"][0]["is_tracked"] is False
        assert block["processes"][0]["deployment"] == ""

    def test_a_node_that_will_not_list_containers_still_reports_its_stats(self):
        """Losing attribution is not a reason to lose the GPU panel."""

        class NoListing(FakeService):
            def list_managed_containers(self, labels=None):
                raise RuntimeError("daemon is down")

        block = node_stats.for_node(
            tools.node_service.control_node(),
            services_for(NoListing(self._with_process())),
        )

        assert block["gpu"][0]["name"] == "NVIDIA GB10"
        assert block["processes"][0]["is_tracked"] is False


# ── Every node ───────────────────────────────────────────────────────────────


class TestTheCluster:
    def test_every_registered_node_is_asked(self):
        asked = []

        def _resolve(node):
            asked.append(node.label)
            return FakeService(spark_stats())

        answer = node_stats.collect(_resolve)

        assert [n["name"] for n in answer["nodes"]] == ["spark-01", "spark-02"]
        assert len(asked) == 2

    def test_the_control_node_is_reached_as_itself_not_as_a_peer(self):
        """Its registry address is a LAN address like any other, and asking
        it as a peer is how a control plane ends up querying somebody else."""
        seen = []

        def _resolve(node):
            seen.append(node.is_self)
            return FakeService(spark_stats())

        node_stats.collect(_resolve)

        assert seen.count(True) == 1

    def test_there_is_one_shape_whatever_the_cluster_size(self):
        """No flat copy of the control node beside the list.

        A payload that answers twice invites a page to read the wrong half and
        call it the cluster — which is the defect this replaced.
        """
        answer = node_stats.collect(services_for(FakeService(spark_stats())))

        assert set(answer) == {"nodes"}
        assert answer["nodes"][0]["is_control_plane"] is True

    def test_one_unreachable_node_does_not_take_the_others_with_it(self):
        def _resolve(node):
            if node.label == "10.0.0.11":
                raise RuntimeError("unreachable")
            return FakeService(spark_stats())

        answer = node_stats.collect(_resolve)

        assert [n["reachable"] for n in answer["nodes"]] == [True, False]
        assert answer["nodes"][0][
            "gpu"
        ], "the control node's panel went with the peer's"

    def test_an_unreadable_registry_still_reports_this_machine(self, monkeypatch):
        """A registry we cannot read is not a machine that does not exist."""
        monkeypatch.setattr(
            tools.node_registry,
            "list_nodes",
            lambda: (_ for _ in ()).throw(RuntimeError("no registry")),
        )

        answer = node_stats.collect(services_for(FakeService(spark_stats())))

        assert len(answer["nodes"]) == 1
        assert answer["nodes"][0]["is_control_plane"] is True


# ── Ending a process ─────────────────────────────────────────────────────────


class TestTerminate:
    def _service_with(self, container_id="abc123abc123", containers=None):
        stats = spark_stats()
        process = stats.processes.add()
        process.pid = 4242
        process.name = "python3"
        process.container_id = container_id
        return FakeService(stats, containers or [])

    def test_a_process_in_our_own_container_is_ended_by_stopping_it(self):
        """Killing the process inside leaves the container holding its ports,
        and whatever supervises it starts the process again."""
        service = self._service_with(
            containers=[FakeContainer("abc123abc123def", "spark-pulse-d1-r0-g1", "d1")]
        )

        result = node_stats.terminate(4242, "10.0.0.11", services=services_for(service))

        assert result["killed"] is True
        assert service.stopped == ["spark-pulse-d1-r0-g1"]
        assert service.terminated == []

    def test_a_process_nothing_claims_is_signalled_directly(self):
        service = self._service_with(container_id="")

        result = node_stats.terminate(4242, "10.0.0.11", services=services_for(service))

        assert result["killed"] is True
        assert service.terminated == [(4242, False)]
        assert service.stopped == []

    def test_a_pid_the_node_does_not_list_on_its_gpu_is_never_signalled(self):
        service = self._service_with(container_id="")

        result = node_stats.terminate(1, "10.0.0.11", services=services_for(service))

        assert result["killed"] is False
        assert "no such process" in result["error"]
        assert service.terminated == [] and service.stopped == []

    def test_an_unreadable_process_list_signals_nothing(self):
        service = self._service_with(container_id="")

        def _unread():
            raise RuntimeError("nvidia-smi timed out")

        service.get_node_stats = _unread
        result = node_stats.terminate(4242, "10.0.0.11", services=services_for(service))

        assert result["killed"] is False
        assert "nvidia-smi timed out" in result["error"]
        assert service.terminated == []

    def test_force_is_carried_to_the_node(self):
        service = self._service_with(container_id="")

        node_stats.terminate(
            4242, "10.0.0.11", force=True, services=services_for(service)
        )

        assert service.terminated == [(4242, True)]

    def test_a_node_that_cannot_be_reached_is_reported_rather_than_raised(self):
        def _refuse(_node):
            raise RuntimeError("10.0.0.11 has no enrolled agent")

        result = node_stats.terminate(4242, "10.0.0.11", services=_refuse)

        assert result["killed"] is False
        assert "no enrolled agent" in result["error"]

    def test_a_node_that_refuses_the_signal_says_why(self):
        class Refusing(FakeService):
            def terminate_process(self, pid, force=False):
                return pb.ProcessTermination(terminated=False, detail="no such process")

        service = Refusing(spark_stats())

        result = node_stats.terminate(9999, "", services=services_for(service))

        assert result["killed"] is False
        assert result["error"].startswith("no such process")


@pytest.mark.parametrize("address", ["", "localhost", "127.0.0.1"])
def test_the_control_node_is_the_default_target(address):
    """An empty node is this machine, as it is everywhere else in the system."""
    seen = []

    def _resolve(node):
        seen.append(node.is_self)
        return FakeService(spark_stats())

    node_stats.terminate(4242, address, services=_resolve)

    assert seen == [True]


# ── The shape of free memory ─────────────────────────────────────────────────


def test_the_memory_shape_is_read_from_the_nodes_buddy_counts():
    stats = spark_stats()
    stats.buddy.page_size_bytes = 4096
    stats.buddy.free_blocks.extend([0] * 9 + [10])

    block = node_stats.for_node("node", services_for(FakeService(stats)))

    assert block["memory_shape"]["contiguous_bytes"] == 10 * 2 * node_stats.MIB
    assert block["memory_shape"]["contiguous_percent"] == 100.0


def test_an_agent_that_sends_no_buddy_counts_reports_no_shape():
    block = node_stats.for_node("node", services_for(FakeService(spark_stats())))
    assert block["reachable"] is True
    assert block["memory_shape"] is None


def test_an_unreachable_node_reports_no_shape():
    block = node_stats.for_node(
        "node", services_for(FakeService(error=RuntimeError("gone")))
    )
    assert block["memory_shape"] is None


# ── The GPU event source (#317) ──────────────────────────────────────────────


def test_a_node_says_whether_its_sensor_is_watching(monkeypatch):
    from spark_pulse.tools import node_events

    sampler = node_events.EventSampler()
    ids = [r.id for r in node_stats._registry_nodes()]
    sampler._sources[ids[0]] = [
        {"source": "sensor", "available": False, "reason": "NVML did not start"}
    ]
    monkeypatch.setattr(node_events, "get_sampler", lambda: sampler)
    answer = node_stats.collect(lambda _node: FakeService(spark_stats()))
    by_id = {n["id"]: n["gpu_events"] for n in answer["nodes"]}
    assert by_id[ids[0]] == {"available": False, "reason": "NVML did not start"}
    # A node the sampler has heard nothing about is unknown, never watching.
    assert by_id[ids[1]] == {"available": None, "reason": None}
