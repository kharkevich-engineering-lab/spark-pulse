"""Pre-flight checks: each one passing, each one failing, and the verdict.

Every failure assertion here checks three things and not one: that the status
is what it should be, that the *node* is named, and that a *remedy* is given.
A pre-flight that says "docker missing" without saying where or what to do is
the mystery it exists to remove.

No real host is touched. The node checker is the simulated one from
``spark_pulse.mock.preflight`` over a host with per-field overrides (what the
node's files, sockets and daemon say), the container
service is a fake bound to a node, and the model verifier is a fake standing in
for the hub-cache walk — which is what lets a two-node failure be exercised on
a machine that is not a Spark and has no peer.
"""

from __future__ import annotations

import importlib
from dataclasses import replace
from typing import Any

import pytest

from spark_pulse.agent import checks as nc
from spark_pulse.mock import node_checks as simulated
from spark_pulse.mock.preflight import SimulatedNodeChecker
from spark_pulse.tools import preflight
from spark_pulse.tools.preflight import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_WARN,
    VERDICT_BLOCKED,
    VERDICT_READY,
    VERDICT_SLOW,
    Check,
    NodeTarget,
)

DIGEST = "sha256:" + "a1" * 32
OTHER_DIGEST = "sha256:" + "b2" * 32
IMAGE = f"ghcr.io/lab/spark-pulse-engine/vllm@{DIGEST}"
MODEL = "org/model-8b"
MODEL_BYTES = 16_000_000_000
IMAGE_BYTES = 26_843_545_600

CONTROL = NodeTarget(
    id="control-1",
    label="spark-01",
    address="192.168.1.100",
    is_control_plane=True,
    ethernet_interface="eth0",
    infiniband_interfaces=("ib0",),
    ranks=(0,),
)
PEER = NodeTarget(
    id="peer-1",
    label="spark-02",
    address="10.0.0.11",
    ssh_user="spark",
    ethernet_interface="eth0",
    infiniband_interfaces=("ib0",),
    ranks=(1,),
)


# ── Fakes ────────────────────────────────────────────────────────────────────


class Probe(SimulatedNodeChecker):
    """The simulated node checker over a host with some fields overridden."""

    def __init__(self, address: str, unreachable: bool = False, **host: Any):
        super().__init__(address, unreachable=unreachable)
        for name, value in host.items():
            assert hasattr(self.host, name), name
            setattr(self.host, name, value)


def gpu(total: int | None, free: int | None, name: str = "NVIDIA H100 80GB HBM3"):
    """One ``nvidia-smi`` row; ``None`` is the ``[N/A]`` a GB10 prints."""
    return (nc.Gpu(0, name, total, free),)


class FakeService:
    """A node-bound container service that only has to answer image_info."""

    def __init__(self, info: dict[str, Any] | None, error: str = ""):
        self.info = info
        self.error = error
        self.asked: list[str] = []

    def image_info(self, ref: str) -> dict[str, Any] | None:
        self.asked.append(ref)
        if self.error:
            raise RuntimeError(self.error)
        return self.info


def image_present(digest: str = DIGEST, image_id: str = "sha256:deadbeef"):
    return {
        "id": image_id,
        "size_bytes": IMAGE_BYTES,
        "repo_digests": [f"ghcr.io/lab/spark-pulse-engine/vllm@{digest}"],
        "repo_tags": [],
    }


def model_presence_factory(
    local_state: str = "verified",
    peer_state: str = "verified",
    peer_error: str | None = None,
    missing: list[str] | None = None,
):
    """A stand-in for ``tools.models.presence`` in its real three-state shape."""

    def _row(node: str, state: str) -> dict[str, Any]:
        present = MODEL_BYTES if state == "verified" else 0
        if state == "partial":
            present = int(MODEL_BYTES * 0.9)
        return {
            "node": node,
            "state": state,
            "present": state == "verified",
            "reason": "1 file(s) missing" if state == "partial" else "",
            "bytes_expected": MODEL_BYTES if state != "absent" else MODEL_BYTES,
            "bytes_present": present,
            "files_present": 42 if state == "verified" else 39,
            "files_expected": 42,
            "missing": list(missing or []),
            "missing_count": len(missing or []),
            "error": peer_error,
        }

    def presence(model: str, nodes: list[str], **_: Any) -> dict[str, Any]:
        local = _row("local", local_state)
        return {
            "model": model,
            "revision": "abc",
            "local": local_state == "verified",
            "local_state": local_state,
            "local_report": local,
            "nodes": [_row(node, peer_state) for node in nodes],
        }

    return presence


def make_plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "recipe_id": "bundled/demo",
        "engine": "vllm",
        "variant": "default",
        "image_ref": IMAGE,
        "image_size_bytes": IMAGE_BYTES,
        "model": MODEL,
        "port": 9000,
        "rendezvous_port": 29501,
        "nodes": [],
        "node_count": 1,
        "ranks": [{"node_rank": 0, "env": {}}],
    }
    plan.update(overrides)
    return plan


def run(
    targets: list[NodeTarget] | None = None,
    plan: dict[str, Any] | None = None,
    probes: dict[str, Probe] | None = None,
    services: dict[str, FakeService] | None = None,
    presence: Any = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The real pre-flight over fakes, with healthy defaults everywhere."""
    targets = targets if targets is not None else [CONTROL]
    plan = plan if plan is not None else make_plan()
    probes = probes if probes is not None else {t.id: Probe(t.address) for t in targets}
    services = (
        services
        if services is not None
        else {t.id: FakeService(image_present()) for t in targets}
    )
    return preflight.run(
        plan=plan,
        targets=targets,
        checker_factory=lambda target: probes[target.id],
        services=lambda node: services[node.id],
        model_presence=presence or model_presence_factory(),
        model_config=lambda _model: config,
    )


def check_of(report: dict[str, Any], check_id: str, node: str = "") -> dict[str, Any]:
    """The first check with ``check_id`` (optionally on ``node``)."""
    for check in report["checks"]:
        if check["id"] == check_id and (not node or check["node"] == node):
            return check
    raise AssertionError(
        f"no {check_id} check for {node or 'any node'} in "
        f"{[(c['id'], c['node']) for c in report['checks']]}"
    )


def assert_named_failure(check: dict[str, Any], node: str, *phrases: str) -> None:
    """A failure has to name the node and hand over a remedy."""
    assert check["status"] == STATUS_FAIL, check
    assert check["node"] == node
    assert node in check["observed"], check["observed"]
    assert check["remedy"].strip(), "a failing check must say what to do"
    for phrase in phrases:
        assert phrase in (check["observed"] + " " + check["remedy"]).lower()


# ── The happy path ───────────────────────────────────────────────────────────


def test_a_healthy_solo_node_passes_every_check():
    report = run()
    statuses = {c["status"] for c in report["checks"]}
    assert statuses == {STATUS_PASS}, [
        c for c in report["checks"] if c["status"] != STATUS_PASS
    ]
    assert report["verdict"] == VERDICT_READY
    assert report["summary"] == "ready: every check passed"
    assert report["can_proceed"] is True
    assert report["estimated_transfer_bytes"] == 0


def test_every_check_runs_on_every_node():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
    )
    for check_id in (
        preflight.CHECK_REACHABILITY,
        preflight.CHECK_DOCKER,
        preflight.CHECK_TOOLKIT,
        preflight.CHECK_GPU,
        preflight.CHECK_IMAGE,
        preflight.CHECK_MODEL,
        preflight.CHECK_PORTS,
        preflight.CHECK_INTERFACES,
        preflight.CHECK_DISK,
    ):
        assert check_of(report, check_id, "spark-01")
        assert check_of(report, check_id, "spark-02")


def test_a_peer_is_actually_asked_rather_than_the_control_node():
    probes = {CONTROL.id: Probe(CONTROL.address), PEER.id: Probe(PEER.address)}
    run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        probes=probes,
    )
    assert probes[PEER.id].requests, "the peer's checker was never used"
    assert any(nc.GPU in r.checks for r in probes[PEER.id].requests)


# ── Reachability ─────────────────────────────────────────────────────────────


def test_an_unreachable_node_fails_and_names_the_node_and_a_remedy():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        probes={
            CONTROL.id: Probe(CONTROL.address),
            PEER.id: Probe(PEER.address, unreachable=True),
        },
    )
    check = check_of(report, preflight.CHECK_REACHABILITY, "spark-02")
    assert_named_failure(check, "spark-02", "agent")
    assert report["verdict"] == VERDICT_BLOCKED
    assert "spark-02" in report["summary"]


def test_an_unreachable_node_reports_one_failure_not_nine():
    report = run(
        targets=[PEER],
        plan=make_plan(nodes=[PEER.address], node_count=1),
        probes={PEER.id: Probe(PEER.address, unreachable=True)},
    )
    assert [c["id"] for c in report["checks"]] == [preflight.CHECK_REACHABILITY]


class OldAgent(Probe):
    """An agent that predates the ``CheckNode`` op."""

    def check(self, request: nc.CheckRequest) -> nc.NodeChecks:
        self.requests.append(request)
        raise nc.NodeChecksUnavailable("command carries no op", outdated=True)


def test_an_agent_too_old_to_check_is_told_apart_from_an_unreachable_node():
    """An old agent is not a missing docker, and not a node that is off.

    It is a node to update: a warning, never a block.
    """
    report = run(probes={CONTROL.id: OldAgent(CONTROL.address)})
    check = check_of(report, preflight.CHECK_REACHABILITY)
    assert check["status"] == STATUS_WARN
    assert check["node"] == "spark-01"
    assert "too old" in check["observed"]
    assert "update the agent" in check["remedy"].lower()
    assert check["detail"]["reachable"] is True
    assert check["detail"]["state"] == "unknown"
    assert report["verdict"] != VERDICT_BLOCKED
    assert report["can_proceed"] is True
    # What only the agent could say is unknown, not passed and not failed.
    for check_id in (
        preflight.CHECK_DOCKER,
        preflight.CHECK_GPU,
        preflight.CHECK_PORTS,
        preflight.CHECK_DISK,
    ):
        unknown = check_of(report, check_id)
        assert unknown["status"] == STATUS_WARN, check_id
        assert unknown["detail"]["state"] == "unknown"
        assert "update the agent" in unknown["remedy"].lower()


# ── Docker and the container toolkit ─────────────────────────────────────────


#: The hook missing and no CDI spec: ``--gpus all`` would have no path.
NO_HOOK = {"hook": False}

#: No hook, but a runtime registered the old way.
RUNTIME_NO_HOOK = {**NO_HOOK, "docker_runtimes": ("nvidia", "runc")}

#: …and Docker reporting no nvidia runtime either.
NO_HOOK_NO_RUNTIME = {**NO_HOOK, "docker_runtimes": ("runc",)}


def test_docker_present_and_responding_passes():
    check = check_of(run(), preflight.CHECK_DOCKER)
    assert check["status"] == STATUS_PASS
    assert "27.5.1" in check["observed"]


def test_a_node_with_no_container_runtime_fails_with_an_install_remedy():
    report = run(probes={CONTROL.id: Probe(CONTROL.address, runtime="unknown")})
    assert_named_failure(
        check_of(report, preflight.CHECK_DOCKER), "spark-01", "install docker"
    )
    assert report["verdict"] == VERDICT_BLOCKED


def test_a_podman_socket_that_answers_nothing_names_the_socket():
    report = run(
        probes={
            CONTROL.id: Probe(
                CONTROL.address,
                runtime="unknown",
                sockets=("/run/user/1000/podman/podman.sock",),
            )
        }
    )
    check = check_of(report, preflight.CHECK_DOCKER)
    assert_named_failure(check, "spark-01", "podman.socket")
    assert "/run/user/1000/podman/podman.sock" in check["observed"]


def test_the_toolkit_hook_passes_without_a_registered_nvidia_runtime():
    # This is the real DGX Spark's shape and the reason the check was rewritten:
    # docker info lists only runc, the toolkit is installed as an OCI hook, and
    # --gpus all works. Demanding a runtime named "nvidia" blocked every deploy
    # on a correctly configured machine.
    check = check_of(run(), preflight.CHECK_TOOLKIT)
    assert check["status"] == STATUS_PASS
    assert "nvidia" not in " ".join(check["detail"]["runtimes"])
    assert check["detail"]["hook"] is True
    assert "--gpus all" in check["observed"]


def test_a_registered_nvidia_runtime_passes_when_the_hook_is_not_on_path():
    check = check_of(
        run(probes={CONTROL.id: Probe(CONTROL.address, **RUNTIME_NO_HOOK)}),
        preflight.CHECK_TOOLKIT,
    )
    assert check["status"] == STATUS_PASS
    assert "nvidia" in check["detail"]["runtimes"]


def test_cdi_device_specs_alone_pass():
    check = check_of(
        run(
            probes={
                CONTROL.id: Probe(
                    CONTROL.address,
                    **NO_HOOK_NO_RUNTIME,
                    cdi_specs=("/etc/cdi/nvidia.yaml",),
                )
            }
        ),
        preflight.CHECK_TOOLKIT,
    )
    assert check["status"] == STATUS_PASS
    assert check["detail"]["cdi_specs"] == ["/etc/cdi/nvidia.yaml"]


def test_no_gpu_path_at_all_fails_because_the_deploy_asks_for_every_gpu():
    check = check_of(
        run(probes={CONTROL.id: Probe(CONTROL.address, **NO_HOOK_NO_RUNTIME)}),
        preflight.CHECK_TOOLKIT,
    )
    assert_named_failure(check, "spark-01", "nvidia-ctk runtime configure")


def test_a_daemon_that_would_not_list_its_runtimes_is_a_toolkit_failure():
    check = check_of(
        run(probes={CONTROL.id: Probe(CONTROL.address, docker_runtimes=None)}),
        preflight.CHECK_TOOLKIT,
    )
    assert check["status"] == STATUS_FAIL
    assert "could not read Docker's runtimes" in check["observed"]


# ── GPU, and the unified-memory honesty ──────────────────────────────────────


def test_a_gpu_with_reported_memory_passes_with_the_nvidia_smi_figure():
    check = check_of(
        run(
            probes={
                CONTROL.id: Probe(CONTROL.address, gpus=gpu(81559, 79000)),
            }
        ),
        preflight.CHECK_GPU,
    )
    assert check["status"] == STATUS_PASS
    assert check["detail"]["memory_source"] == "nvidia-smi"


def test_no_gpu_visible_fails_and_names_the_node():
    check = check_of(
        run(
            probes={
                CONTROL.id: Probe(
                    CONTROL.address,
                    gpus=(),
                    gpu_error="nvidia-smi: command not found",
                )
            }
        ),
        preflight.CHECK_GPU,
    )
    assert_named_failure(check, "spark-01", "driver")


def test_unreported_gpu_memory_does_not_fail_the_node():
    """On this hardware nvidia-smi reports no GPU memory at all. Ever.

    Believing the ``[N/A]`` as zero would fail a perfectly healthy Spark, so
    the free figure comes from ``/proc/meminfo`` and the node passes.
    """
    check = check_of(run(), preflight.CHECK_GPU)
    assert check["status"] == STATUS_PASS
    assert check["detail"]["memory_source"] == "meminfo"
    assert check["detail"]["gpus"][0]["memory_free_mib"] is None
    assert "unified" in check["observed"]
    assert "/proc/meminfo" in check["observed"]


def test_gpu_memory_unavailable_everywhere_warns_rather_than_fails():
    check = check_of(
        run(
            probes={
                CONTROL.id: Probe(
                    CONTROL.address, mem_total_bytes=None, mem_available_bytes=None
                )
            }
        ),
        preflight.CHECK_GPU,
    )
    assert check["status"] == STATUS_WARN
    assert check["detail"]["free_bytes"] is None
    assert "unavailable" in check["observed"]
    assert check["remedy"]


def test_gpu_memory_unavailable_is_an_advisory_not_a_delay():
    report = run(
        probes={
            CONTROL.id: Probe(
                CONTROL.address, mem_total_bytes=None, mem_available_bytes=None
            )
        }
    )
    assert report["verdict"] == VERDICT_READY
    assert [c["id"] for c in report["advisories"]] == [preflight.CHECK_GPU]
    assert report["delaying"] == []


# ── Image ────────────────────────────────────────────────────────────────────


def test_a_matching_digest_passes():
    check = check_of(run(), preflight.CHECK_IMAGE)
    assert check["status"] == STATUS_PASS
    assert check["detail"]["pull_required"] is False


def test_an_absent_image_is_a_warning_not_a_failure():
    """A pull is a wait, not a defect. Failing here trains operators to ignore
    the pre-flight, which is the only way it can actually do harm."""
    report = run(services={CONTROL.id: FakeService(None)})
    check = check_of(report, preflight.CHECK_IMAGE)
    assert check["status"] == STATUS_WARN
    assert check["node"] == "spark-01"
    assert check["detail"]["pull_required"] is True
    assert check["delay_bytes"] == IMAGE_BYTES
    assert "25.0 GB" in check["observed"]
    assert "spark-01" in check["observed"]
    assert "Engines page" in check["remedy"]
    assert report["can_proceed"] is True


def test_digest_drift_warns_and_says_a_pull_is_needed():
    report = run(
        services={
            CONTROL.id: FakeService(image_present(digest=OTHER_DIGEST, image_id="x"))
        }
    )
    check = check_of(report, preflight.CHECK_IMAGE)
    assert check["status"] == STATUS_WARN
    assert OTHER_DIGEST in check["observed"]
    assert DIGEST in check["observed"]
    assert check["detail"]["pull_required"] is True


def test_an_image_we_cannot_ask_about_assumes_a_pull_rather_than_claiming_one():
    report = run(services={CONTROL.id: FakeService(None, error="daemon is gone")})
    check = check_of(report, preflight.CHECK_IMAGE)
    assert check["status"] == STATUS_WARN
    assert "daemon is gone" in check["observed"]
    assert "spark-01" in check["observed"]
    assert check["remedy"]


def test_an_absent_image_makes_the_deployment_slow_not_blocked():
    report = run(services={CONTROL.id: FakeService(None)})
    assert report["verdict"] == VERDICT_SLOW
    assert report["estimated_transfer_bytes"] == IMAGE_BYTES
    assert "25.0 GB" in report["summary"]


# ── What a pull moves (#210) ─────────────────────────────────────────────────


def _fleet(monkeypatch, platforms: dict[str, str]) -> None:
    from spark_pulse import tools
    from spark_pulse.tools.recipe_fit import FleetNode

    monkeypatch.setattr(
        tools.recipe_fit,
        "fleet",
        lambda **_kw: [FleetNode(i, i, p) for i, p in platforms.items()],
    )


def test_a_pull_is_sized_by_the_registry_for_the_nodes_platform(monkeypatch):
    """The registry's figure for this node's platform, not a size on disk and
    not an assumed 25 GB: the lab's llama.cpp image moves 1.9 GB."""
    from spark_pulse import tools

    _fleet(monkeypatch, {CONTROL.id: "linux/amd64"})
    asked: list[tuple[str, str]] = []

    def transfer_bytes(ref: str, platform: str) -> int:
        asked.append((ref, platform))
        return 1_858_335_427

    monkeypatch.setattr(tools.image_size, "transfer_bytes", transfer_bytes)
    report = run(services={CONTROL.id: FakeService(None)})

    check = check_of(report, preflight.CHECK_IMAGE)
    assert asked == [(IMAGE, "linux/amd64")]
    assert check["delay_bytes"] == 1_858_335_427
    assert "about 1.7 GB will transfer" in check["observed"]
    assert report["estimated_transfer_bytes"] == 1_858_335_427


def test_a_node_that_holds_the_image_asks_the_registry_nothing(monkeypatch):
    from spark_pulse import tools

    _fleet(monkeypatch, {CONTROL.id: "linux/arm64"})
    monkeypatch.setattr(
        tools.image_size,
        "transfer_bytes",
        lambda *_a: pytest.fail("a node with the image needs no size"),
    )
    assert check_of(run(), preflight.CHECK_IMAGE)["status"] == STATUS_PASS


def test_a_size_nothing_can_report_is_said_to_be_unknown(monkeypatch):
    """No registry answer, no copy anywhere: a pull is still a wait, but its
    size is not invented."""
    from spark_pulse import tools

    _fleet(monkeypatch, {CONTROL.id: "linux/amd64"})
    monkeypatch.setattr(tools.image_size, "transfer_bytes", lambda *_a: None)
    report = run(
        plan=make_plan(image_size_bytes=None), services={CONTROL.id: FakeService(None)}
    )

    check = check_of(report, preflight.CHECK_IMAGE)
    assert check["delay_bytes"] == 0
    assert "pull of unknown size" in check["observed"]
    assert "25.0 GB" not in check["observed"]
    assert report["verdict"] == VERDICT_SLOW
    assert "data of unreported size" in report["summary"]


# ── Model ────────────────────────────────────────────────────────────────────


def test_a_verified_model_passes():
    check = check_of(run(), preflight.CHECK_MODEL)
    assert check["status"] == STATUS_PASS
    assert check["detail"]["state"] == "verified"


def test_a_partial_model_warns_and_names_what_is_missing():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
        presence=model_presence_factory(
            peer_state="partial",
            missing=["model-00040-of-00042.safetensors"],
        ),
    )
    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert check["status"] == STATUS_WARN
    assert "spark-02" in check["observed"]
    assert "model-00040-of-00042.safetensors" in check["observed"]
    assert "Replicate on the Models page" in check["remedy"]
    assert check["delay_bytes"] > 0


def _pair_report(**presence: Any) -> dict[str, Any]:
    return run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
        presence=model_presence_factory(**presence),
    )


def test_a_model_the_deploy_will_copy_says_so_instead_of_asking_for_a_sync():
    """The control node holds it and the worker does not: the deploy copies it
    before any rank starts, so the remedy is nothing to do, and a wait."""
    report = _pair_report(peer_state="absent")

    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert check["status"] == STATUS_WARN
    assert check["observed"] == (
        f"{MODEL} is not on spark-02; the deploy copies 14.9 GB from the "
        "control node before any rank starts"
    )
    assert "Nothing to do first" in check["remedy"]
    assert "Replicate before deploying" not in check["remedy"]
    assert "must be copied first" not in check["observed"]
    # Still a wait, and still counted as one.
    assert check["delay_bytes"] == MODEL_BYTES
    assert report["verdict"] == VERDICT_SLOW


def test_a_partial_model_the_deploy_will_finish_says_so():
    report = _pair_report(
        peer_state="partial", missing=["model-00040-of-00042.safetensors"]
    )

    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert check["status"] == STATUS_WARN
    assert check["observed"].endswith("; the deploy sends what is missing first")
    assert "the deploy finishes it before any rank starts" in check["remedy"]
    assert "so finish it first" not in check["remedy"]


def test_a_model_the_control_node_cannot_send_still_has_to_be_copied_by_hand():
    """No verified copy here means the deploy has nothing to copy from."""
    report = _pair_report(local_state="absent", peer_state="absent")

    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert check["status"] == STATUS_WARN
    assert "must be copied first" in check["observed"]
    assert "the deploy copies" not in check["observed"]
    assert "download it here first" in check["remedy"]


def test_a_node_that_could_not_be_asked_is_not_promised_a_copy():
    """The deploy only warns about such a node and copies nothing to it."""
    report = _pair_report(peer_state="absent", peer_error="agent not connected")

    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert check["status"] == preflight.STATUS_FAIL
    assert "the deploy copies" not in check["observed"]
    real = importlib.import_module("spark_pulse.tools.preflight")
    rows, _largest = real._model_rows(
        [CONTROL, PEER],
        make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        model_presence_factory(peer_state="absent", peer_error="not connected"),
    )
    assert rows[PEER.id]["copied_by_deploy"] is False


def test_an_rpc_worker_is_not_promised_a_copy_it_will_not_get():
    """Only rank zero loads on an engine whose workers serve over RPC, so the
    deploy copies nothing to the others."""
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(
            nodes=[CONTROL.address, PEER.address], node_count=2, rpc_port=50052
        ),
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
        presence=model_presence_factory(peer_state="absent"),
    )

    check = check_of(report, preflight.CHECK_MODEL, "spark-02")
    assert "the deploy copies" not in check["observed"]


def test_an_absent_model_warns_with_the_bytes_that_must_move():
    report = run(presence=model_presence_factory(local_state="absent"))
    check = check_of(report, preflight.CHECK_MODEL)
    assert check["status"] == STATUS_WARN
    assert check["delay_bytes"] == MODEL_BYTES
    assert report["verdict"] == VERDICT_SLOW


def test_a_model_we_cannot_verify_fails_and_names_the_node():
    def presence(model: str, nodes: list[str], **_: Any) -> dict[str, Any]:
        raise RuntimeError("python3 not found on the node")

    report = run(presence=presence)
    check = check_of(report, preflight.CHECK_MODEL)
    assert_named_failure(check, "spark-01", "python3")


def test_a_recipe_with_no_model_of_its_own_passes_the_model_check():
    check = check_of(run(plan=make_plan(model="")), preflight.CHECK_MODEL)
    assert check["status"] == STATUS_PASS


# ── Ports ────────────────────────────────────────────────────────────────────


def test_a_free_api_port_passes_on_every_node():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
    )
    for node in ("spark-01", "spark-02"):
        check = check_of(report, preflight.CHECK_PORTS, node)
        assert check["status"] == STATUS_PASS


def busy(*ports: int) -> dict[str, Any]:
    """Host overrides: these ports are listening on top of what a Spark serves."""
    return {"listening": (*simulated.SIM_LISTENING_PORTS, *ports)}


def test_a_busy_api_port_fails_on_the_peer_not_only_on_the_control_plane():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        probes={
            CONTROL.id: Probe(CONTROL.address),
            PEER.id: Probe(PEER.address, **busy(9000)),
        },
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
    )
    check = check_of(report, preflight.CHECK_PORTS, "spark-02")
    assert_named_failure(check, "spark-02", "9000")
    assert check_of(report, preflight.CHECK_PORTS, "spark-01")["status"] == STATUS_PASS
    assert report["verdict"] == VERDICT_BLOCKED


def test_a_busy_rendezvous_port_fails_above_one_node():
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(nodes=[CONTROL.address, PEER.address], node_count=2),
        probes={
            CONTROL.id: Probe(CONTROL.address, **busy(29501)),
            PEER.id: Probe(PEER.address),
        },
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
    )
    check = next(
        c
        for c in report["checks"]
        if c["id"] == preflight.CHECK_PORTS
        and c["detail"].get("role") == "rendezvous port"
        and c["node"] == "spark-01"
    )
    assert_named_failure(check, "spark-01", "29501")


def test_a_busy_rendezvous_port_only_warns_at_one_node():
    """Below two nodes the engine derives a file-based store and never binds it."""
    report = run(probes={CONTROL.id: Probe(CONTROL.address, **busy(29501))})
    check = next(
        c
        for c in report["checks"]
        if c["id"] == preflight.CHECK_PORTS
        and c["detail"].get("role") == "rendezvous port"
    )
    assert check["status"] == STATUS_WARN
    assert "spark-01" in check["observed"]
    assert check["remedy"]
    assert report["verdict"] == VERDICT_READY


def rpc_plan(**over: Any) -> dict[str, Any]:
    """A two-node llama.cpp-over-RPC plan: the workers are the servers."""
    return make_plan(
        nodes=[CONTROL.address, PEER.address],
        node_count=2,
        engine="llama-cpp",
        variant="prism",
        port=8080,
        rendezvous_port=None,
        rpc_port=50052,
        **over,
    )


def rpc_check(report: dict[str, Any], node: str) -> dict[str, Any] | None:
    for check in report["checks"]:
        if (
            check["id"] == preflight.CHECK_PORTS
            and check["detail"].get("role") == "RPC port"
            and check["node"] == node
        ):
            return check
    return None


def test_a_busy_rpc_port_fails_on_the_worker_that_would_bind_it():
    report = run(
        targets=[CONTROL, PEER],
        plan=rpc_plan(),
        probes={
            CONTROL.id: Probe(CONTROL.address),
            PEER.id: Probe(PEER.address, **busy(50052)),
        },
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
    )
    check = rpc_check(report, "spark-02")
    assert_named_failure(check, "spark-02", "50052")
    assert report["verdict"] == VERDICT_BLOCKED


def test_the_rpc_port_is_not_checked_on_the_head_which_binds_nothing():
    """The mirror image of the rendezvous port. Rank zero is the RPC *client*:
    reporting a conflict there would block a deploy over a port this
    deployment never touches on that machine."""
    report = run(
        targets=[CONTROL, PEER],
        plan=rpc_plan(),
        probes={
            CONTROL.id: Probe(CONTROL.address, **busy(50052)),
            PEER.id: Probe(PEER.address),
        },
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
    )
    assert rpc_check(report, "spark-01") is None
    assert rpc_check(report, "spark-02")["status"] == STATUS_PASS
    assert report["verdict"] == VERDICT_READY


def test_a_free_rpc_port_names_the_role_so_a_reader_knows_which_port_it_is():
    check = rpc_check(
        run(
            targets=[CONTROL, PEER],
            plan=rpc_plan(),
            services={
                CONTROL.id: FakeService(image_present()),
                PEER.id: FakeService(image_present()),
            },
        ),
        "spark-02",
    )
    assert check["status"] == STATUS_PASS
    assert check["title"] == "RPC port 50052"
    assert "50052" in check["observed"]


def test_ports_we_cannot_list_warn_rather_than_claim_they_are_free():
    check = check_of(
        run(probes={CONTROL.id: Probe(CONTROL.address, listening=None)}),
        preflight.CHECK_PORTS,
    )
    assert check["status"] == STATUS_WARN
    assert "spark-01" in check["observed"]
    assert check["remedy"]


# ── Interfaces ───────────────────────────────────────────────────────────────


def two_node_plan(**over: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "nodes": [CONTROL.address, PEER.address],
        "node_count": 2,
        "ranks": [
            {"node_rank": 0, "env": {"NCCL_SOCKET_IFNAME": "enp1s0f0np0"}},
            {"node_rank": 1, "env": {"NCCL_SOCKET_IFNAME": "enp1s0f0np0"}},
        ],
    }
    defaults.update(over)
    return make_plan(**defaults)


def two_node_services() -> dict[str, FakeService]:
    return {
        CONTROL.id: FakeService(image_present()),
        PEER.id: FakeService(image_present()),
    }


def test_pinned_interfaces_that_exist_pass():
    report = run(
        targets=[CONTROL, PEER], plan=two_node_plan(), services=two_node_services()
    )
    for node in ("spark-01", "spark-02"):
        assert check_of(report, preflight.CHECK_INTERFACES, node)["status"] == (
            STATUS_PASS
        )


def test_a_missing_pinned_socket_interface_fails_and_says_it_aborts():
    """``NCCL_SOCKET_IFNAME`` is find-or-fail, and the remedy has to say so."""
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[
                {"node_rank": 0, "env": {"NCCL_SOCKET_IFNAME": "enp1s0f0np0"}},
                {"node_rank": 1, "env": {"NCCL_SOCKET_IFNAME": "enp9s0f9np9"}},
            ]
        ),
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_INTERFACES, "spark-02")
    assert_named_failure(check, "spark-02", "enp9s0f9np9", "aborts the collective")
    assert check_of(report, preflight.CHECK_INTERFACES, "spark-01")["status"] == (
        STATUS_PASS
    )
    assert report["verdict"] == VERDICT_BLOCKED


def test_a_missing_roce_device_fails_and_says_it_drops_to_tcp_silently():
    """``NCCL_IB_HCA`` is *not* find-or-fail, and that is the worse case.

    A selector matching no device leaves NCCL with zero IB devices, which
    disables the IB plugin and falls through to sockets at INFO level. The
    deployment serves, slowly, and says nothing — so the remedy must not
    describe it as an abort.
    """
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[
                {"node_rank": 0, "env": {"NCCL_IB_HCA": "rocep1s0f1"}},
                {"node_rank": 1, "env": {"NCCL_IB_HCA": "rocep9s9f9"}},
            ]
        ),
        services=two_node_services(),
    )
    check = next(
        c
        for c in report["checks"]
        if c["id"] == preflight.CHECK_INTERFACES
        and c["detail"].get("interface") == "rocep9s9f9"
    )
    assert_named_failure(check, "spark-02", "rocep9s9f9", "tcp sockets")
    assert "without an error" in check["remedy"]


def test_the_registry_supplies_the_names_when_the_plan_pins_none_yet():
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[{"node_rank": 0, "env": {}}, {"node_rank": 1, "env": {}}]
        ),
        services=two_node_services(),
    )
    names = {
        c["detail"].get("interface")
        for c in report["checks"]
        if c["id"] == preflight.CHECK_INTERFACES
    }
    assert names == {"eth0", "ib0"}


def test_interfaces_are_not_checked_at_one_node():
    """The engines gate fabric pinning on the node count; so does this."""
    report = run()
    assert not [c for c in report["checks"] if c["id"] == preflight.CHECK_INTERFACES]


def test_a_plan_pinning_nothing_at_all_warns_about_autoselection():
    bare = NodeTarget(id="bare", label="spark-03", address="10.0.0.12", ranks=(1,))
    report = run(
        targets=[CONTROL, bare],
        plan=two_node_plan(
            nodes=[CONTROL.address, bare.address],
            ranks=[{"node_rank": 0, "env": {}}, {"node_rank": 1, "env": {}}],
        ),
        services={
            CONTROL.id: FakeService(image_present()),
            bare.id: FakeService(image_present()),
        },
    )
    check = check_of(report, preflight.CHECK_INTERFACES, "spark-03")
    assert check["status"] == STATUS_WARN
    assert "spark-03" in check["observed"]
    assert check["remedy"]


# ── Fabric ───────────────────────────────────────────────────────────────────
#
# Everything below checks the node's ConnectX cabling against what the launch
# was configured for, which is upstream's ``detect_interfaces`` applied to a
# peer rather than to the launcher's own machine. The simulated probe answers
# with the exact ``ibdev2netdev`` output ``docs/NETWORKING.md`` prints at lines
# 22-27: one cable in the outermost port, so two of four RoCE devices up.


def fabric_probe(address: str, ibdev: str = "", addrs: str = "") -> Probe:
    """A node whose reported fabric is overridden and nothing else."""
    body = (ibdev or simulated.SIM_IBDEV2NETDEV) + "\n== addr\n"
    body += addrs or simulated.SIM_IP_ADDRESSES
    return Probe(address, fabric_output=body)


def fabric_plan(control_env: dict[str, str], peer_env: dict[str, str]):
    return two_node_plan(
        ranks=[
            {"node_rank": 0, "env": control_env},
            {"node_rank": 1, "env": peer_env},
        ]
    )


BOTH_TWINS = {
    "NCCL_SOCKET_IFNAME": "enp1s0f0np0",
    "NCCL_IB_HCA": "rocep1s0f1,roceP2p1s0f1",
}


def test_a_node_with_both_roce_twins_pinned_passes():
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(BOTH_TWINS, BOTH_TWINS),
        services=two_node_services(),
    )
    for node in ("spark-01", "spark-02"):
        check = check_of(report, preflight.CHECK_FABRIC, node)
        assert check["status"] == STATUS_PASS
        assert "rocep1s0f1,roceP2p1s0f1" in check["observed"]


def test_pinning_one_twin_of_a_port_warns_and_names_the_other():
    """The twin rule, NETWORKING.md lines 15-40.

    A QSFP port gets one PCIe 5.0 x4 link, presented as two RoCE devices, so
    NCCL reaches full bandwidth only when told both. Naming one is a silent
    halving rather than a failure, which is why upstream never has to refuse
    it — it just always passes both.
    """
    one_twin = {**BOTH_TWINS, "NCCL_IB_HCA": "rocep1s0f1"}
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(one_twin, BOTH_TWINS),
        services=two_node_services(),
    )

    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "roceP2p1s0f1" in check["observed"]
    assert "NCCL_IB_HCA=rocep1s0f1,roceP2p1s0f1" in check["remedy"]
    # The peer named both, so it has nothing to say.
    assert check_of(report, preflight.CHECK_FABRIC, "spark-02")["status"] == STATUS_PASS


MESH_IBDEV = (
    "rocep1s0f0 port 1 ==> enp1s0f0np0 (Up)\n"
    "rocep1s0f1 port 1 ==> enp1s0f1np1 (Up)\n"
    "roceP2p1s0f0 port 1 ==> enP2p1s0f0np0 (Up)\n"
    "roceP2p1s0f1 port 1 ==> enP2p1s0f1np1 (Up)"
)

MESH_ADDRS = (
    "2: enp1s0f0np0    inet 192.168.177.11/24 scope global enp1s0f0np0\n"
    "3: enP2p1s0f0np0    inet 192.168.178.11/24 scope global enP2p1s0f0np0\n"
    "4: enp1s0f1np1    inet 192.168.187.11/24 scope global enp1s0f1np1\n"
    "5: enP2p1s0f1np1    inet 192.168.188.11/24 scope global enP2p1s0f1np1\n"
    "6: enP7s7    inet 10.0.0.11/24 scope global enP7s7"
)

ALL_FOUR = "rocep1s0f0,rocep1s0f1,roceP2p1s0f0,roceP2p1s0f1"


def test_a_mesh_cabled_node_without_the_mesh_settings_warns():
    """``autodiscover.sh`` lines 186-190 set three NCCL variables in mesh mode.

    They configure NCCL itself, not the engine, and a ring whose link pairs
    land on different subnets does not route without them.
    """
    # Four ports up is the mesh only at three nodes; at two it is both cables
    # between a pair, which must not get these settings. The plan says three.
    plan = fabric_plan(
        {"NCCL_SOCKET_IFNAME": "enP7s7", "NCCL_IB_HCA": ALL_FOUR},
        BOTH_TWINS,
    )
    plan["node_count"] = 3
    report = run(
        targets=[CONTROL, PEER],
        plan=plan,
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, MESH_IBDEV, MESH_ADDRS),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )

    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "NCCL_IB_SUBNET_AWARE_ROUTING" in check["observed"]
    assert "NCCL_NET_PLUGIN=none" in check["remedy"]


def test_a_mesh_cabled_node_that_carries_them_passes():
    mesh_env = {
        "NCCL_SOCKET_IFNAME": "enP7s7",
        "NCCL_IB_HCA": ALL_FOUR,
        "NCCL_NET_PLUGIN": "none",
        "NCCL_IB_SUBNET_AWARE_ROUTING": "1",
        "NCCL_IB_MERGE_NICS": "0",
    }
    plan = fabric_plan(mesh_env, BOTH_TWINS)
    plan["node_count"] = 3
    report = run(
        targets=[CONTROL, PEER],
        plan=plan,
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, MESH_IBDEV, MESH_ADDRS),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    assert check_of(report, preflight.CHECK_FABRIC, "spark-01")["status"] == STATUS_PASS


def test_both_cables_between_two_nodes_is_a_pair_and_needs_no_mesh_settings():
    """NVIDIA allows a second cable between two Sparks. Upstream would read
    four ports up as the mesh and demand its settings; at two nodes it is
    both cables, and the mesh settings would cost the second cable its point."""
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(
            {"NCCL_SOCKET_IFNAME": "enp1s0f0np0", "NCCL_IB_HCA": ALL_FOUR},
            BOTH_TWINS,
        ),
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, MESH_IBDEV, MESH_ADDRS),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_PASS, check
    assert "both cables" in check["observed"]


def test_both_cables_between_two_nodes_carrying_the_mesh_settings_warns():
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(
            {
                "NCCL_SOCKET_IFNAME": "enp1s0f0np0",
                "NCCL_IB_HCA": ALL_FOUR,
                "NCCL_IB_MERGE_NICS": "0",
            },
            BOTH_TWINS,
        ),
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, MESH_IBDEV, MESH_ADDRS),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "NCCL_IB_MERGE_NICS" in check["observed"]


def test_a_single_cable_node_carrying_the_mesh_settings_warns():
    strayed = {**BOTH_TWINS, "NCCL_IB_SUBNET_AWARE_ROUTING": "1"}
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(strayed, BOTH_TWINS),
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "single cable" in check["observed"]


def test_an_unaddressed_twin_fails_the_way_autodiscovery_refuses():
    """autodiscover.sh lines 94-101: an up ``enp*`` link must carry an IP."""
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(BOTH_TWINS, BOTH_TWINS),
        probes={
            CONTROL.id: fabric_probe(
                CONTROL.address,
                addrs="2: enP2p1s0f1np1    inet 192.168.178.11/24 scope global x",
            ),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert_named_failure(check, "spark-01", "enp1s0f1np1", "netplan")
    assert report["verdict"] == VERDICT_BLOCKED


def test_two_links_on_one_subnet_fail():
    """autodiscover.sh lines 103-117, and NETWORKING.md line 133 in bold."""
    same_subnet = (
        "3: enp1s0f1np1    inet 192.168.177.11/24 scope global enp1s0f1np1\n"
        "4: enP2p1s0f1np1    inet 192.168.177.12/24 scope global enP2p1s0f1np1"
    )
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(BOTH_TWINS, BOTH_TWINS),
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, addrs=same_subnet),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert_named_failure(check, "spark-01", "192.168.177.0/24", "netplan")


def test_a_port_count_that_is_neither_two_nor_four_fails():
    """autodiscover.sh line 193 refuses by number; so does this."""
    three_up = (
        "rocep1s0f0 port 1 ==> enp1s0f0np0 (Up)\n"
        "rocep1s0f1 port 1 ==> enp1s0f1np1 (Up)\n"
        "roceP2p1s0f1 port 1 ==> enP2p1s0f1np1 (Up)"
    )
    three_addrs = (
        "2: enp1s0f0np0    inet 192.168.177.11/24 scope global enp1s0f0np0\n"
        "3: enp1s0f1np1    inet 192.168.187.11/24 scope global enp1s0f1np1\n"
        "4: enP2p1s0f1np1    inet 192.168.188.11/24 scope global enP2p1s0f1np1"
    )
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(BOTH_TWINS, BOTH_TWINS),
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, three_up, three_addrs),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert_named_failure(check, "spark-01", "(3)", "cabling")


def test_a_node_with_no_connectx_warns_rather_than_blocking():
    """We take interface names from the registry, so a fabricless pair runs.

    Upstream refuses here because ``ETH_IF`` has nowhere to come from. Ours
    comes from the node's registry record, so the honest answer is that this
    will work over sockets and be far slower.
    """
    report = run(
        targets=[CONTROL, PEER],
        plan=fabric_plan(BOTH_TWINS, BOTH_TWINS),
        probes={
            CONTROL.id: fabric_probe(CONTROL.address, ibdev="   ", addrs="   "),
            PEER.id: fabric_probe(PEER.address),
        },
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_FABRIC, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "no ConnectX ports" in check["observed"]
    assert report["verdict"] != VERDICT_BLOCKED


def test_the_fabric_is_not_checked_at_one_node():
    """Same gate as interface pinning: one machine never touches the fabric."""
    report = run()
    assert not [c for c in report["checks"] if c["id"] == preflight.CHECK_FABRIC]


# ── Disk ─────────────────────────────────────────────────────────────────────


def test_enough_disk_passes_and_says_how_much_is_needed():
    report = run(services={CONTROL.id: FakeService(None)})
    check = check_of(report, preflight.CHECK_DISK)
    assert check["status"] == STATUS_PASS
    assert check["detail"]["needed_bytes"] > IMAGE_BYTES


def test_too_little_disk_fails_and_names_the_node_and_a_remedy():
    report = run(
        services={CONTROL.id: FakeService(None)},
        probes={
            CONTROL.id: Probe(
                CONTROL.address,
                disk_total_bytes=100_000_000 * 1024,
                disk_free_bytes=1_000_000 * 1024,
            )
        },
    )
    check = check_of(report, preflight.CHECK_DISK)
    assert_named_failure(check, "spark-01", "prune")
    assert report["verdict"] == VERDICT_BLOCKED


def test_disk_we_cannot_measure_warns_when_something_has_to_land():
    check = check_of(
        run(
            services={CONTROL.id: FakeService(None)},
            probes={CONTROL.id: Probe(CONTROL.address, disk_total_bytes=None)},
        ),
        preflight.CHECK_DISK,
    )
    assert check["status"] == STATUS_WARN
    assert "spark-01" in check["observed"]
    assert check["remedy"]


def test_a_model_of_unknown_size_is_reported_rather_than_guessed():
    def presence(model: str, nodes: list[str], **_: Any) -> dict[str, Any]:
        return {
            "model": model,
            "local_state": "absent",
            "local_report": {"state": "absent", "bytes_expected": 0},
            "nodes": [],
        }

    check = check_of(run(presence=presence), preflight.CHECK_DISK)
    assert check["status"] == STATUS_WARN
    assert "how big" in check["observed"]
    assert check["remedy"]


# ── GPU memory: will it fit ──────────────────────────────────────────────────


#: A 32-layer grouped-query model, as its own ``config.json`` carries it. The
#: arithmetic itself is exercised in ``test_tools_vram.py``; what is tested
#: here is that the pre-flight feeds it the right node's numbers and reports
#: the answer in a way an operator can act on.
CONFIG_8B = {
    "model_type": "llama",
    "num_hidden_layers": 32,
    "num_attention_heads": 32,
    "num_key_value_heads": 8,
    "hidden_size": 4096,
    "torch_dtype": "bfloat16",
    "max_position_embeddings": 131072,
}


def test_a_model_that_fits_passes_and_says_what_the_cache_costs():
    report = run(plan=make_plan(params={"max_model_len": 8192}), config=CONFIG_8B)
    check = check_of(report, preflight.CHECK_VRAM)

    assert check["status"] == STATUS_PASS
    assert "8,192 tokens" in check["observed"], "the context length is the variable"
    assert check["detail"]["fits"] is True
    assert check["detail"]["kv_bytes"] == 2 * 32 * 8 * 128 * 2 * 8192
    assert check["detail"]["weight_bytes"] == MODEL_BYTES


def test_the_context_length_alone_can_be_what_does_not_fit():
    """The failure this check exists to catch.

    Same node, same weights, same everything — only ``max_model_len`` moves,
    and the deploy goes from comfortable to impossible. Nothing on disk says
    so, which is why an operator cannot see it coming.
    """
    fits = run(plan=make_plan(params={"max_model_len": 8192}), config=CONFIG_8B)
    assert check_of(fits, preflight.CHECK_VRAM)["detail"]["fits"] is True

    report = run(
        plan=make_plan(params={"max_model_len": 131072, "max_num_seqs": 8}),
        config=CONFIG_8B,
    )
    check = check_of(report, preflight.CHECK_VRAM)

    assert check["status"] == STATUS_WARN
    assert "spark-01" in check["observed"], "a warning has to name the node"
    assert "max_model_len" in check["remedy"], "and say which knob moves it"
    assert check["detail"]["fits"] is False


def test_it_warns_rather_than_blocks_the_deploy():
    """The estimate cannot know what the engine will do with
    ``gpu_memory_utilization`` or a quantised cache. A check that refused a
    deploy on arithmetic this soft would be wrong often enough to be turned
    off, and off is worse than advisory."""
    report = run(
        plan=make_plan(params={"max_model_len": 131072, "max_num_seqs": 8}),
        config=CONFIG_8B,
    )

    assert report["can_proceed"] is True
    assert report["verdict"] == VERDICT_READY
    assert preflight.CHECK_VRAM in [c["id"] for c in report["advisories"]]


def test_each_node_is_sized_against_its_own_free_memory():
    """Two machines, one plan: the one with a gigabyte free is the one that
    cannot take it, and the report has to say which."""
    report = run(
        targets=[CONTROL, PEER],
        plan=make_plan(
            nodes=[CONTROL.address, PEER.address],
            node_count=2,
            params={"max_model_len": 8192},
        ),
        probes={
            CONTROL.id: Probe(CONTROL.address),
            PEER.id: Probe(
                PEER.address,
                mem_total_bytes=133_000_000 * 1024,
                mem_available_bytes=1_000_000 * 1024,
            ),
        },
        services={
            CONTROL.id: FakeService(image_present()),
            PEER.id: FakeService(image_present()),
        },
        config=CONFIG_8B,
    )

    assert check_of(report, preflight.CHECK_VRAM, "spark-01")["status"] == STATUS_PASS
    crowded = check_of(report, preflight.CHECK_VRAM, "spark-02")
    assert crowded["status"] == STATUS_WARN
    assert "spark-02" in crowded["observed"]


def test_an_unknown_fit_is_not_an_amber_light():
    """A model nobody has downloaded yet has no measured weights and usually
    no cached config either. An advisory there would fire on most pre-flights
    an operator ever runs, and the one that means something would be skimmed
    past with the rest. It still says what it could not work out."""
    report = run(plan=make_plan(params={"max_model_len": 8192}), config=None)
    check = check_of(report, preflight.CHECK_VRAM)

    assert check["status"] == STATUS_PASS
    assert "could not work out" in check["observed"]
    assert "attention" in check["observed"], "and why — the config said nothing"
    assert check["detail"]["fits"] is None
    assert report["verdict"] == VERDICT_READY


def test_a_node_that_reported_no_free_memory_is_only_complained_about_once():
    """The GPU check already carries that complaint. Saying it twice is how a
    report becomes something nobody reads to the end."""
    report = run(
        plan=make_plan(params={"max_model_len": 8192}),
        probes={
            CONTROL.id: Probe(
                CONTROL.address, mem_total_bytes=None, mem_available_bytes=None
            )
        },
        config=CONFIG_8B,
    )
    check = check_of(report, preflight.CHECK_VRAM)

    assert check["status"] == STATUS_PASS
    assert check["detail"]["total_bytes"] is not None, "the need is still reported"
    assert check["detail"]["available_bytes"] is None
    assert [c["id"] for c in report["advisories"]] == [preflight.CHECK_GPU]


def test_a_recipe_with_no_model_of_its_own_has_nothing_to_size():
    check = check_of(run(plan=make_plan(model="")), preflight.CHECK_VRAM)

    assert check["status"] == STATUS_PASS
    assert "nothing to size" in check["observed"]


# ── The verdict ──────────────────────────────────────────────────────────────


def _c(status: str, node: str = "spark-01", delay: int = 0, costs: bool = False):
    return Check(
        id="x",
        title="t",
        node=node,
        node_id=node,
        status=status,
        observed="o",
        remedy="r",
        delay_bytes=delay,
        costs_time=costs or delay > 0,
    )


def test_the_verdict_separates_blocked_from_slow():
    blocked, why = preflight.verdict_for(
        [_c(STATUS_FAIL), _c(STATUS_WARN, delay=IMAGE_BYTES)]
    )
    assert blocked == VERDICT_BLOCKED
    assert "cannot proceed" in why

    slow, why = preflight.verdict_for(
        [_c(STATUS_PASS), _c(STATUS_WARN, delay=IMAGE_BYTES)]
    )
    assert slow == VERDICT_SLOW
    assert "25.0 GB" in why


def test_a_warning_that_costs_nothing_does_not_make_a_deployment_slow():
    verdict, why = preflight.verdict_for([_c(STATUS_PASS), _c(STATUS_WARN)])
    assert verdict == VERDICT_READY
    assert "advisory" in why


def test_a_transfer_of_unknown_size_is_still_slow():
    verdict, why = preflight.verdict_for([_c(STATUS_WARN, costs=True)])
    assert verdict == VERDICT_SLOW
    assert "unreported size" in why


def test_the_verdict_names_the_nodes_that_blocked_it():
    verdict, why = preflight.verdict_for(
        [_c(STATUS_FAIL, node="spark-02"), _c(STATUS_FAIL, node="spark-03")]
    )
    assert verdict == VERDICT_BLOCKED
    assert "spark-02" in why and "spark-03" in why


def test_every_non_passing_check_names_its_node_and_a_remedy():
    """The whole contract, swept across a deliberately unhappy cluster."""
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[
                {"node_rank": 0, "env": {"NCCL_SOCKET_IFNAME": "nope0"}},
                {"node_rank": 1, "env": {"NCCL_SOCKET_IFNAME": "enp1s0f0np0"}},
            ]
        ),
        probes={
            CONTROL.id: Probe(CONTROL.address, **busy(9000)),
            PEER.id: Probe(PEER.address),
        },
        services={CONTROL.id: FakeService(None), PEER.id: FakeService(None)},
        presence=model_presence_factory(local_state="absent", peer_state="partial"),
    )
    bad = [c for c in report["checks"] if c["status"] != STATUS_PASS]
    assert len(bad) >= 6
    for check in bad:
        assert check["node"] in {"spark-01", "spark-02"}, check
        assert check["node"] in check["observed"], check
        assert check["remedy"].strip(), check


# ── The simulated twin ───────────────────────────────────────────────────────

RECIPE = "bundled/qwen2.5-0.5b-instruct"

#: One GPU per node, so a two-node plan has to occupy two ranks; a recipe left
#: at tp=1 is refused before the pre-flight has a plan to check.
TWO_WAY = {"tensor_parallel": 2}


def test_the_mock_twin_exports_everything_the_real_module_does():
    """Both ``__init__`` lists carry preflight, so both must satisfy callers."""
    from spark_pulse.mock import preflight as mock_preflight

    missing = set(preflight.__all__) - set(dir(mock_preflight))
    assert not missing, f"the mock is missing {sorted(missing)}"


def test_simulation_runs_the_real_checks_over_a_simulated_host():
    from spark_pulse import tools

    report = tools.preflight.run(RECIPE)
    assert report["verdict"] in preflight.VERDICTS
    assert report["plan"]["engine"]
    gpu = check_of(report, preflight.CHECK_GPU)
    # The simulated Spark reports no GPU memory, as the real one does.
    assert gpu["status"] == STATUS_PASS
    assert gpu["detail"]["memory_source"] == "meminfo"


def test_simulation_reports_a_peer_that_has_to_pull_the_image():
    from spark_pulse import tools

    report = tools.preflight.run(
        RECIPE, nodes=["192.168.1.100", "10.0.0.11"], params=TWO_WAY
    )
    image = check_of(report, preflight.CHECK_IMAGE, "spark-02")
    assert image["status"] == STATUS_WARN
    assert image["detail"]["pull_required"] is True
    assert report["verdict"] == VERDICT_SLOW


def test_simulation_can_make_a_node_unreachable():
    from spark_pulse import tools
    from spark_pulse.mock import preflight as mock_preflight

    mock_preflight.UNREACHABLE.add("10.0.0.11")
    report = tools.preflight.run(
        RECIPE, nodes=["192.168.1.100", "10.0.0.11"], params=TWO_WAY
    )
    assert report["verdict"] == VERDICT_BLOCKED
    assert_named_failure(
        check_of(report, preflight.CHECK_REACHABILITY, "spark-02"), "spark-02"
    )


def test_a_solo_plan_targets_the_control_node_rather_than_nothing():
    """A cluster of size one is a cluster, and its one node is this machine."""
    targets = preflight.targets_for(make_plan())
    assert len(targets) == 1
    assert targets[0].is_control_plane is True
    assert targets[0].label == "spark-01"


def test_targets_carry_the_registry_names_and_ssh_users():
    targets = preflight.targets_for(
        make_plan(nodes=["192.168.1.100", "10.0.0.11"], node_count=2)
    )
    assert [t.label for t in targets] == ["spark-01", "spark-02"]
    assert targets[0].is_control_plane is True
    assert targets[1].ssh_user == "spark"
    assert targets[1].ranks == (1,)


def test_an_address_the_registry_has_never_seen_is_still_a_target():
    targets = preflight.targets_for(make_plan(nodes=["10.9.9.9"], node_count=1))
    assert [t.label for t in targets] == ["10.9.9.9"]
    assert targets[0].is_control_plane is False


# ── Selector grammar ─────────────────────────────────────────────────────────
#
# ``NCCL_IB_HCA`` and ``NCCL_SOCKET_IFNAME`` share a grammar that is not a
# plain list of names: ``^`` inverts the list, ``=`` forces exact matching, an
# entry may carry ``:port[:rail[:plane]]``, and matching is by prefix
# otherwise. Checking the raw tokens against /sys fails values NCCL accepts.


def test_a_plain_list_is_the_names_it_contains():
    assert preflight.selector_names("rocep1s0f1,roceP2p1s0f1") == {
        "rocep1s0f1",
        "roceP2p1s0f1",
    }


def test_the_port_suffix_is_not_part_of_the_device_name():
    """``=mlx5_0:1,mlx5_1:1`` is one of the doc's own examples."""
    assert preflight.selector_names("=mlx5_0:1,mlx5_1:1") == {"mlx5_0", "mlx5_1"}
    assert preflight.selector_names("=mlx5_0:1:0:0") == {"mlx5_0"}


def test_an_exclusion_list_asks_a_different_question_and_is_not_checked():
    """``^`` names what to avoid, so "does it exist" is meaningless."""
    assert preflight.selector_names("^=mlx5_1,mlx5_4") == set()
    assert preflight.selector_names("^docker") == set()


def test_an_empty_selector_is_no_selector():
    assert preflight.selector_names("") == set()
    assert preflight.selector_names("   ") == set()


def test_a_prefix_selector_passes_when_something_matches_it():
    """Matching is by prefix unless the list is introduced by ``=``.

    ``mlx5`` meaning "every mlx5 device" is legal, and demanding an exact
    ``/sys`` entry called ``mlx5`` would fail it.
    """
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[
                {"node_rank": 0, "env": {"NCCL_IB_HCA": "rocep"}},
                {"node_rank": 1, "env": {"NCCL_IB_HCA": "rocep1s0f1:1"}},
            ]
        ),
        services=two_node_services(),
    )
    for node in ("spark-01", "spark-02"):
        statuses = {
            c["status"]
            for c in report["checks"]
            if c["id"] == preflight.CHECK_INTERFACES and c["node"] == node
        }
        assert STATUS_FAIL not in statuses


def test_an_exclusion_list_is_not_reported_as_a_missing_device():
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(
            ranks=[
                {"node_rank": 0, "env": {"NCCL_IB_HCA": "^=rocep1s0f0"}},
                {"node_rank": 1, "env": {"NCCL_IB_HCA": "^=rocep1s0f0"}},
            ]
        ),
        services=two_node_services(),
    )
    named = {
        c["detail"].get("interface")
        for c in report["checks"]
        if c["id"] == preflight.CHECK_INTERFACES
    }
    assert "rocep1s0f0" not in named


import importlib as _importlib  # noqa: E402

#: The real pre-flight submodule (the mock is what ``preflight`` binds to
#: under simulation, and it neither exports ``AgentNodeChecker`` nor takes the
#: ``services`` seam; these tests are about the real agent transport).
_real_preflight = _importlib.import_module("spark_pulse.tools.preflight")


# ── The agent-backed node checker (the production transport) ──────────────────


class _FakeMachineService:
    """Stands in for a node's agent, recording the request it was asked."""

    def __init__(self, reply: Any = None, raises: Exception | None = None):
        self._reply = reply if reply is not None else nc.NodeChecks()
        self._raises = raises
        self.requests: list[Any] = []

    def check_node(self, request: Any) -> Any:
        self.requests.append(request)
        if self._raises is not None:
            raise self._raises
        return self._reply.to_pb()


class TestAgentNodeChecker:
    def _checker(self, service: Any):
        return _real_preflight.AgentNodeChecker(lambda _n: service, node=object())

    def test_a_reply_that_arrives_is_typed_findings(self):
        reply = nc.NodeChecks(
            findings=[
                nc.Finding("gpu", "gpu", nc.STATUS_OK, "gpu.reported", "", {"n": 1})
            ],
            mem_total_bytes=1024,
        )
        service = _FakeMachineService(reply)
        got = self._checker(service).check(nc.CheckRequest(checks=[nc.GPU]))
        assert got.of_check("gpu")[0].reason == "gpu.reported"
        assert got.mem_total_bytes == 1024
        # The request reaches the agent as typed fields, never as a command.
        assert service.requests[0].checks == [nc.GPU]

    def test_an_unreachable_node_says_so(self):
        from spark_pulse.agent.errors import NodeUnreachable

        service = _FakeMachineService(raises=NodeUnreachable("agent not connected"))
        with pytest.raises(nc.NodeChecksUnavailable) as caught:
            self._checker(service).check(nc.CheckRequest())
        assert "not connected" in caught.value.reason
        assert caught.value.outdated is False

    def test_an_agent_too_old_for_the_op_says_to_update_it(self):
        from spark_pulse.agent.errors import NodeOperationError

        service = _FakeMachineService(
            raises=NodeOperationError("n1", "ValueError", "command carries no op")
        )
        with pytest.raises(nc.NodeChecksUnavailable) as caught:
            self._checker(service).check(nc.CheckRequest())
        assert caught.value.outdated is True
        assert "no op" in caught.value.reason

    def test_a_resolver_that_raises_is_unavailable_not_an_exception(self):
        # service_for raises NoAgent before the runtime is up; a whole node's
        # gather must not crash on it.
        from spark_pulse.tools.node_service import NoAgent

        def resolve(_node):
            raise NoAgent("the agent transport is not running")

        checker = _real_preflight.AgentNodeChecker(resolve, node=object())
        with pytest.raises(nc.NodeChecksUnavailable) as caught:
            checker.check(nc.CheckRequest())
        assert "not running" in caught.value.reason


class TestCheckerFor:
    def test_the_control_node_is_resolved_over_loopback(self):
        seen: dict[str, Any] = {}

        def services(node: Any) -> Any:
            seen["node"] = node
            return _FakeMachineService()

        _real_preflight.checker_for(CONTROL, services=services).check(nc.CheckRequest())
        node = seen["node"]
        # Empty address + is_self is how node_service reaches this machine's
        # own agent, never a local branch.
        assert node.address == ""
        assert node.is_self is True

    def test_a_peer_is_resolved_by_address(self):
        seen: dict[str, Any] = {}

        def services(node: Any) -> Any:
            seen["node"] = node
            return _FakeMachineService()

        _real_preflight.checker_for(PEER, services=services).check(nc.CheckRequest())
        node = seen["node"]
        assert node.address == "10.0.0.11"
        assert node.is_self is False
        assert node.ssh_user == "spark"


class TestRequest:
    """What the pre-flight asks, and that it sends policy rather than shell."""

    def test_a_request_names_the_checks_and_the_policy(self):
        probe = Probe(CONTROL.address)
        run(probes={CONTROL.id: probe})
        first = probe.requests[0]
        assert nc.RUNTIME in first.checks and nc.GPU in first.checks
        assert first.ports, "the ports the plan binds travel as numbers"
        assert all(isinstance(port, int) for port, _role, _fatal in first.ports)
        assert first.shape_huge_block_bytes == 2 * 1024 * 1024
        disk = [r for r in probe.requests if nc.DISK in r.checks]
        assert disk and disk[0].disk_headroom > 1, "the disk policy travels too"


# ── Memory shape ─────────────────────────────────────────────────────────────


def test_the_spark_as_read_passes_and_says_how_much_is_contiguous():
    check = check_of(run(), preflight.CHECK_MEMORY_SHAPE)
    assert check["status"] == STATUS_PASS
    assert "blocks of 2 MiB or more" in check["observed"]
    assert "spark-01" in check["observed"]
    assert check["detail"]["largest_block_bytes"] == 32 * 1024 * 1024
    # MemAvailable is far above the buddy allocator's free: that gap is cache.
    assert check["detail"]["reclaimable_bytes"] > 0
    assert "cache the kernel can drop" in check["observed"]


def test_shredded_free_memory_warns_with_the_tidy_line():
    report = run(
        probes={
            CONTROL.id: Probe(
                CONTROL.address,
                page_size=4096,
                buddyinfo="Node 0, zone Normal 0 0 0 0 0 0 0 0 4096\n",
            )
        }
    )
    check = check_of(report, preflight.CHECK_MEMORY_SHAPE)
    assert check["status"] == STATUS_WARN
    assert "Tidy memory" in check["remedy"]
    # Advice, not a delay: the deploy is still ready.
    assert report["verdict"] == VERDICT_READY


#: Read from a node on which two engine starts failed in cuDevicePrimaryCtxRetain
#: with CUDA_ERROR_OUT_OF_MEMORY while 21 and 22 GB were available: 17.7 GB free
#: in zone Normal, one block of 1 MiB and nothing larger. The DMA zone still
#: held large blocks.
NO_UNBROKEN = (
    "Node 0, zone      DMA      0      0      0      0      0      0      0"
    "      0      0      0     40      0      0      0\n"
    "Node 0, zone   Normal  76914 110422 122007  85562  48876  23079  11310"
    "   4580      1      0      0      0      0      0\n"
)


def test_no_unbroken_block_in_zone_normal_says_the_engine_may_not_start():
    report = run(
        probes={
            CONTROL.id: Probe(CONTROL.address, page_size=4096, buddyinfo=NO_UNBROKEN)
        }
    )
    check = check_of(report, preflight.CHECK_MEMORY_SHAPE)
    assert check["status"] == STATUS_WARN
    assert check["detail"]["no_unbroken_block"] is True
    assert "may not start at all" in check["observed"]
    assert "CUDA_ERROR_OUT_OF_MEMORY" in check["observed"]
    assert "reboot" in check["remedy"]
    # The DMA zone's large blocks do not hide it.
    assert check["detail"]["normal_largest_block_bytes"] == 1024 * 1024
    # A warning, not a block: no measured threshold backs a refusal.
    assert report["verdict"] == VERDICT_READY


def test_a_healthy_zone_normal_has_no_such_warning():
    check = check_of(run(), preflight.CHECK_MEMORY_SHAPE)
    assert not check["detail"].get("no_unbroken_block")


def test_a_node_that_cannot_read_buddyinfo_gets_no_shape_line():
    report = run(probes={CONTROL.id: Probe(CONTROL.address, buddyinfo="")})
    assert preflight.CHECK_MEMORY_SHAPE not in {c["id"] for c in report["checks"]}


def test_a_card_with_its_own_memory_gets_no_shape_line():
    report = run(probes={CONTROL.id: Probe(CONTROL.address, gpus=gpu(81559, 79000))})
    assert preflight.CHECK_MEMORY_SHAPE not in {c["id"] for c in report["checks"]}


def test_the_hub_path_goes_to_each_node_relative_to_its_own_home(monkeypatch):
    """A peer's home is not this machine's: the agent expands ``~/``."""
    from pathlib import Path

    monkeypatch.setattr(
        _real_preflight, "_hub_dir", lambda: str(Path.home() / ".cache/huggingface/hub")
    )
    probe = Probe(PEER.address)
    run(
        targets=[PEER],
        plan=make_plan(nodes=[PEER.address], node_count=1),
        probes={PEER.id: probe},
        services={PEER.id: FakeService(None)},
    )
    disk = [r for r in probe.requests if nc.DISK in r.checks][0]
    weights = [path for path, role, _need in disk.paths if role == "weights"]
    assert weights == ["~/.cache/huggingface/hub"]
    assert str(Path.home()) not in weights[0]


def test_an_hf_home_outside_the_home_goes_as_it_is(monkeypatch):
    monkeypatch.setattr(_real_preflight, "_hub_dir", lambda: "/data/hf/hub")
    probe = Probe(CONTROL.address)
    run(probes={CONTROL.id: probe}, services={CONTROL.id: FakeService(None)})
    disk = [r for r in probe.requests if nc.DISK in r.checks][0]
    assert [p for p, role, _n in disk.paths if role == "weights"] == ["/data/hf/hub"]


# ── An old agent still answers what it can ───────────────────────────────────


def test_an_old_agent_with_the_image_and_weights_present_reads_ready_with_a_warn():
    """It predates ``CheckNode``, not the container service or the catalogue."""
    report = run(probes={CONTROL.id: OldAgent(CONTROL.address)})
    assert report["verdict"] == VERDICT_READY
    assert report["can_proceed"] is True
    assert check_of(report, preflight.CHECK_IMAGE)["status"] == STATUS_PASS
    assert check_of(report, preflight.CHECK_MODEL)["status"] == STATUS_PASS
    assert check_of(report, preflight.CHECK_REACHABILITY)["status"] == STATUS_WARN
    assert report["delays"] is False


# ── The image store is measured where the runtime said it was ────────────────


def test_the_image_store_path_is_the_root_the_first_reply_named():
    probe = Probe(CONTROL.address, docker_root="/data/docker")
    run(probes={CONTROL.id: probe}, services={CONTROL.id: FakeService(None)})
    disk = [r for r in probe.requests if nc.DISK in r.checks][0]
    assert [p for p, role, _n in disk.paths if role == nc.IMAGE_STORE] == [
        "/data/docker"
    ]


def test_with_no_known_root_the_image_store_is_unmeasured_not_guessed():
    probe = Probe(CONTROL.address, runtime="unknown")
    report = run(probes={CONTROL.id: probe}, services={CONTROL.id: FakeService(None)})
    disk = [r for r in probe.requests if nc.DISK in r.checks][0]
    assert [p for p, role, _n in disk.paths if role == nc.IMAGE_STORE] == [""]
    unmeasured = [
        c
        for c in report["checks"]
        if c["id"] == preflight.CHECK_DISK and c["detail"].get("role") == "image"
    ]
    assert len(unmeasured) == 1 and unmeasured[0]["status"] == STATUS_WARN
    assert "could not measure" in unmeasured[0]["observed"]


# ── No reading returned is not a pass ────────────────────────────────────────


class Mute(Probe):
    """An agent that answers, with none of the findings asked for."""

    def check(self, request: nc.CheckRequest) -> nc.NodeChecks:
        self.requests.append(request)
        return nc.NodeChecks()


def test_ports_the_agent_returned_nothing_for_warn_that_they_could_not_be_asked():
    report = run(probes={CONTROL.id: Mute(CONTROL.address)})
    check = check_of(report, preflight.CHECK_PORTS)
    assert check["status"] == STATUS_WARN
    assert "could not list listening ports" in check["observed"]


def test_interfaces_the_agent_returned_nothing_for_warn_that_they_could_not_be_asked():
    report = run(
        targets=[CONTROL, PEER],
        plan=two_node_plan(),
        probes={CONTROL.id: Mute(CONTROL.address), PEER.id: Probe(PEER.address)},
        services=two_node_services(),
    )
    check = check_of(report, preflight.CHECK_INTERFACES, "spark-01")
    assert check["status"] == STATUS_WARN
    assert "could not list interfaces" in check["observed"]


# ── The fabric: the heartbeat first, then the typed read ─────────────────────


def test_a_heartbeat_with_no_roce_links_is_answered_by_the_typed_fabric_read(
    monkeypatch,
):
    from spark_pulse.agent import agent_pb2 as pb

    reply = nc.NodeChecks(
        roce_links=[pb.RoceLink(hca="rocep1s0f1", netdev="enp1s0f1np1", is_up=True)],
        interfaces=[
            pb.NetworkInterface(
                name="enp1s0f1np1", ip="192.168.177.11", prefix_length=24, is_up=True
            )
        ],
    )
    service = _FakeMachineService(reply)
    monkeypatch.setattr(_real_preflight, "_fabric_from_agent", lambda *_a, **_k: None)
    checker = _real_preflight.AgentNodeChecker(
        lambda _n: service, node=object(), target=PEER
    )
    fabric = checker.fabric(2)
    assert service.requests[0].checks == [nc.FABRIC]
    assert [p.hca for p in fabric.ports] == ["rocep1s0f1"]
    assert fabric.ports[0].is_up is True


def test_the_heartbeats_fabric_is_used_without_asking_again(monkeypatch):
    service = _FakeMachineService()
    sentinel = object()
    monkeypatch.setattr(_real_preflight, "_fabric_from_agent", lambda *_a: sentinel)
    checker = _real_preflight.AgentNodeChecker(
        lambda _n: service, node=object(), target=PEER
    )
    assert checker.fabric(2) is sentinel
    assert service.requests == []


def test_a_daemon_that_did_not_answer_in_time_is_unknown_not_absent():
    from spark_pulse.tools.backends import runtime_report

    reply = nc.NodeChecks(
        findings=[
            nc.Finding(
                "container-runtime",
                "daemon",
                nc.STATUS_UNKNOWN,
                "runtime.timeout",
                "",
                {"seconds": 20},
            ),
            nc.Finding(
                "gpu-access",
                "gpu",
                nc.STATUS_UNKNOWN,
                "gpu_access.runtime_timeout",
            ),
        ],
        runtime="unknown",
    )
    found = {f.check: f for f in runtime_report.report_from(reply, "spark-01").findings}
    assert found["container-runtime"].status == "unknown"
    assert "did not answer in time" in found["container-runtime"].detail
    assert "no daemon" not in found["container-runtime"].detail.lower()
    assert found["gpu-access"].status == "unknown"


def test_no_ports_wanted_means_no_ports_line_at_all():
    report = run(
        probes={CONTROL.id: Mute(CONTROL.address)},
        plan=make_plan(port=0, rendezvous_port=0),
    )
    assert [c for c in report["checks"] if c["id"] == preflight.CHECK_PORTS] == []


def test_an_agent_too_old_to_watch_the_engine_is_a_warning_not_a_block():
    from unittest.mock import patch

    from spark_pulse import tools
    import importlib

    pf = importlib.import_module("spark_pulse.tools.preflight")
    target = pf.NodeTarget(id="n1", label="spark-a", address="10.0.0.1")

    with patch.object(tools.agent_update, "lacks_liveness_probe", return_value=True):
        checks = pf._check_agent(target, None)
    assert [c.status for c in checks] == [pf.STATUS_WARN]
    assert "spark-a" in checks[0].observed

    with patch.object(tools.agent_update, "lacks_liveness_probe", return_value=False):
        assert pf._check_agent(target, None) == []


# ── Splitting the model ──────────────────────────────────────────────────────


def _split_report(width: int, engine: str = "vllm", **shape: Any) -> dict[str, Any]:
    third = replace(PEER, id="peer-2", label="spark-03", address="10.0.0.12")
    targets = [CONTROL, PEER, third]
    config = {
        "num_attention_heads": 32,
        "num_key_value_heads": 8,
        "num_hidden_layers": 48,
        "hidden_size": 4096,
        **shape,
    }
    command = f"vllm serve m --tensor-parallel-size {width}"
    return run(
        targets,
        plan=make_plan(
            nodes=[t.address for t in targets],
            node_count=3,
            engine=engine,
            launch_command=command,
            params={"tensor_parallel": width},
        ),
        config=config,
    )


def _split_checks(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in report["checks"] if c["id"] == preflight.CHECK_SPLIT]


@pytest.mark.parametrize("engine", ["vllm", "sglang"])
def test_a_width_the_heads_do_not_divide_by_blocks_once_and_offers_a_shape(engine):
    report = _split_report(3, engine)
    (check,) = _split_checks(report)
    assert check["status"] == STATUS_FAIL
    assert check["node"] == "spark-01"
    assert "32 attention heads and 8 key/value heads" in check["observed"]
    assert check["detail"]["suggest_tensor_parallel"] == 1
    assert check["detail"]["suggest_pipeline_parallel"] == 3
    assert report["can_proceed"] is False


def test_a_width_that_divides_or_a_config_that_does_not_say_is_not_reported():
    assert (
        _split_checks(_split_report(3, num_attention_heads=48, num_key_value_heads=12))
        == []
    )
    assert _split_checks(_split_report(3, num_attention_heads=None)) == []
    assert _split_checks(_split_report(3, engine="llama-cpp")) == []
