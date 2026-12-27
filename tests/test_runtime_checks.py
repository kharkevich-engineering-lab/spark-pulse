"""The container runtime's checks, per runtime, behind the run backend (#168, #365).

The agent judges its own runtime (``agent/src/executor/checks/runtime.rs``, with
its own tests over fixture trees) and answers ``CheckNode`` with typed findings.
What is held here is the control plane's half: the backend asks for them through
``diagnose``, words each ``reason_code``, keeps *could not ask* apart from *no
GPU path*, and the simulated agent judges a Docker, a Podman and an unknown
host as the real one does.
"""

from __future__ import annotations

import pytest

from spark_pulse.agent import checks as nc
from spark_pulse.mock import node_checks as simulated
from spark_pulse.mock import profiles
from spark_pulse.tools import preflight
from spark_pulse.tools.backends import DockerBackend, runtime_report
from spark_pulse.tools.preflight import STATUS_FAIL, STATUS_PASS, STATUS_WARN

from tests.test_tools_preflight import CONTROL, Probe, check_of, run


def ask(host: simulated.SimHost):
    """A ``check`` callable over a simulated host, as the doctor builds one."""
    return lambda request: simulated.answer(request, host)


def diagnose(host: simulated.SimHost, label: str = "spark-02"):
    return DockerBackend().diagnose("n1", label, ask(host))


def by_check(report: runtime_report.RuntimeReport) -> dict:
    return {f.check: f for f in report.findings}


PODMAN = simulated.host_for(profiles.WORKSTATION)


# ── Which checks apply follows what the agent reports ───────────────────────


@pytest.mark.parametrize(
    "host,runtime,checks",
    [
        (simulated.SimHost(), "docker", {"docker-daemon", "gpu-access"}),
        (
            PODMAN,
            "podman",
            {"podman-daemon", "gpu-access", "podman-socket", "subuid"},
        ),
        (
            simulated.SimHost(runtime="unknown"),
            "unknown",
            {"container-runtime", "gpu-access"},
        ),
    ],
)
def test_the_checks_follow_the_runtime_the_agent_reached(host, runtime, checks):
    report = diagnose(host)
    assert report.runtime == runtime
    assert set(by_check(report)) == checks


def test_a_node_nobody_could_ask_is_unknown_never_ok():
    def silent(_request):
        raise nc.NodeChecksUnavailable("its agent is not connected")

    report = DockerBackend().diagnose("n1", "spark-02", silent)
    found = by_check(report)
    assert found["container-runtime"].status == "unknown"
    assert "its agent is not connected" in found["container-runtime"].detail
    # Could not ask is not "no GPU path".
    assert found["gpu-access"].status == "unknown"


def test_an_agent_too_old_for_the_op_is_told_to_update():
    def old(_request):
        raise nc.NodeChecksUnavailable("command carries no op", outdated=True)

    found = by_check(DockerBackend().diagnose("n1", "spark-02", old))
    assert "too old" in found["container-runtime"].detail
    assert "Update the agent" in found["container-runtime"].remedy


def test_with_no_connection_to_ask_the_report_is_unknown():
    found = by_check(DockerBackend().diagnose("n1", "spark-02"))
    assert found["container-runtime"].status == "unknown"


def test_the_backend_asks_for_the_runtime_alone():
    asked = []

    def record(request):
        asked.append(request)
        return simulated.answer(request, simulated.SimHost())

    DockerBackend().diagnose("n1", "spark-02", record)
    assert [r.checks for r in asked] == [[nc.RUNTIME]]


# ── Docker ───────────────────────────────────────────────────────────────────


def test_docker_reports_its_version_and_where_it_keeps_images():
    host = simulated.SimHost(docker_version="29.2.1", docker_root="/data/docker")
    report = diagnose(host)
    found = by_check(report)
    assert found["docker-daemon"].status == "ok"
    assert "29.2.1" in found["docker-daemon"].detail
    assert report.storage_root == "/data/docker"
    assert found["gpu-access"].status == "ok"


def test_a_daemon_that_would_not_list_its_runtimes_is_broken():
    found = by_check(diagnose(simulated.SimHost(docker_runtimes=None)))
    assert found["gpu-access"].status == "broken"
    assert "could not read Docker's runtimes" in found["gpu-access"].detail


def test_no_gpu_path_is_broken_with_the_toolkit_remedy():
    host = simulated.SimHost(hook=False, docker_runtimes=("runc",))
    gpu = by_check(diagnose(host))["gpu-access"]
    assert gpu.status == "broken"
    assert "nvidia-ctk runtime configure" in gpu.remedy


# ── Podman ───────────────────────────────────────────────────────────────────


def test_a_healthy_rootless_podman_node():
    report = diagnose(PODMAN, "desk")
    found = by_check(report)
    assert report.runtime == "podman"
    assert found["podman-daemon"].status == "ok"
    assert "rootless" in found["podman-daemon"].detail
    assert found["gpu-access"].status == "ok"
    assert "nvidia.com/gpu=all" in found["gpu-access"].detail
    assert found["podman-socket"].status == "ok"
    assert found["subuid"].status == "ok"
    assert report.storage_root == profiles.WORKSTATION.store_root


def test_podman_without_a_cdi_gpu_is_broken_with_the_generate_command():
    host = simulated.host_for(profiles.WORKSTATION)
    host.cdi_devices = ()
    gpu = by_check(diagnose(host, "desk"))["gpu-access"]
    assert gpu.status == "broken"
    assert "nvidia-ctk cdi generate" in gpu.remedy


def test_a_socket_that_was_only_started_is_a_warning():
    host = simulated.host_for(profiles.WORKSTATION)
    host.socket_state = "disabled"
    socket = by_check(diagnose(host, "desk"))["podman-socket"]
    assert socket.status == "warn"
    assert "after a reboot" in socket.detail
    assert "enable --now podman.socket" in socket.remedy


def test_missing_subordinate_ids_are_named():
    host = simulated.host_for(profiles.WORKSTATION)
    host.subuid_missing = ("/etc/subuid", "/etc/subgid")
    subuid = by_check(diagnose(host, "desk"))["subuid"]
    assert subuid.status == "broken"
    assert "/etc/subuid, /etc/subgid" in subuid.detail
    assert "usermod --add-subuids" in subuid.remedy


def test_rootful_podman_skips_the_rootless_checks():
    host = simulated.host_for(profiles.WORKSTATION)
    host.rootless = False
    found = by_check(diagnose(host, "desk"))
    assert "podman-socket" not in found and "subuid" not in found


# ── An agent that reached no daemon ──────────────────────────────────────────


def test_no_daemon_names_the_podman_socket_that_exists():
    host = simulated.SimHost(
        runtime="unknown", sockets=("/run/user/1000/podman/podman.sock",)
    )
    found = by_check(diagnose(host, "desk"))
    daemon = found["container-runtime"]
    assert daemon.status == "broken"
    assert "/run/user/1000/podman/podman.sock" in daemon.detail
    assert "podman.socket" in daemon.remedy
    assert found["gpu-access"].status == "broken"


def test_no_daemon_and_no_socket_says_to_install_one():
    daemon = by_check(diagnose(simulated.SimHost(runtime="unknown")))
    assert "Install Docker Engine" in daemon["container-runtime"].remedy


def test_a_reason_the_control_plane_has_no_words_for_is_not_dropped():
    reply = nc.NodeChecks(
        runtime="docker",
        findings=[nc.Finding("gpu-access", "gpu", nc.STATUS_WARN, "gpu_access.new")],
    )
    found = runtime_report.report_from(reply, "spark-02").findings[0]
    assert found.status == "warn"
    assert "gpu_access.new" in found.detail


# ── The pre-flight renders the same findings ─────────────────────────────────


def test_the_preflight_on_a_podman_node_does_not_ask_docker():
    """What blocked every deploy on the desktop: ``docker info`` via the shim."""
    report = run(probes={CONTROL.id: Probe(CONTROL.address, **_podman_fields())})
    daemon = check_of(report, preflight.CHECK_DOCKER)
    assert daemon["status"] == STATUS_PASS
    assert daemon["title"] == "Podman"
    assert check_of(report, preflight.CHECK_TOOLKIT)["status"] == STATUS_PASS
    assert check_of(report, "podman_socket")["status"] == STATUS_PASS


def test_the_preflight_warns_about_a_socket_that_will_not_survive_a_reboot():
    fields = _podman_fields(socket_state="disabled", subuid_missing=("/etc/subuid",))
    report = run(probes={CONTROL.id: Probe(CONTROL.address, **fields)})
    assert check_of(report, "podman_socket")["status"] == STATUS_WARN
    assert check_of(report, "subuid")["status"] == STATUS_FAIL


def _podman_fields(**over):
    host = simulated.host_for(profiles.WORKSTATION)
    fields = {
        name: getattr(host, name)
        for name in (
            "runtime",
            "podman_version",
            "rootless",
            "cdi_devices",
            "store_root",
        )
    }
    return {**fields, **over}


def test_rootless_podman_6_2_0_is_broken_for_a_gpu_engine_and_says_to_upgrade():
    host = simulated.host_for(profiles.WORKSTATION)
    host.podman_version = "6.2.0"
    daemon = by_check(diagnose(host, "desk"))["podman-daemon"]
    assert daemon.status == "broken"
    assert "6.2.1 or later" in daemon.remedy
    assert "cannot start" in daemon.detail

    report = run(
        probes={
            CONTROL.id: Probe(CONTROL.address, **_podman_fields(podman_version="6.2.0"))
        }
    )
    assert check_of(report, preflight.CHECK_DOCKER)["status"] == STATUS_FAIL
    assert report["verdict"] == "blocked"


@pytest.mark.parametrize(
    "version,rootless", [("6.2.1", True), ("6.1.9", True), ("6.2.0", False)]
)
def test_only_rootless_6_2_0_is_named(version, rootless):
    assert not runtime_report.podman_cannot_start_gpu(version, rootless)


def test_the_hubs_wait_covers_the_agents_worst_case_and_the_budgets_have_not_drifted():
    from pathlib import Path
    import re

    source = (
        Path(__file__).resolve().parent.parent / "agent/src/executor/checks/runtime.rs"
    ).read_text()

    def seconds(name: str) -> int:
        match = re.search(rf"{name}: Duration = Duration::from_secs\((\d+)\)", source)
        assert match, name
        return int(match.group(1))

    assert seconds("DAEMON_TIMEOUT") == nc.AGENT_DAEMON_TIMEOUT
    assert seconds("SYSTEMCTL_TIMEOUT") == nc.AGENT_SYSTEMCTL_TIMEOUT
    assert nc.RUNTIME_CHECK_HUB_TIMEOUT >= (
        nc.AGENT_DAEMON_TIMEOUT + nc.AGENT_SYSTEMCTL_TIMEOUT + 5
    )
