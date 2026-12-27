"""What a node's container runtime needs to run an engine, as the doctor and the
pre-flight report it (#168, #365).

The agent judges its own runtime. It knows which one it reached and reads the
daemon, ``/etc/cdi`` and ``/var/run/cdi``, the Docker daemon's registered
runtimes, ``/etc/subuid`` and ``/etc/subgid`` and the user's ``podman.socket``
itself, and answers ``CheckNode`` with one typed finding per check — a status, a
``reason_code`` and the readings (``agent/src/executor/checks/runtime.rs``).
Nothing is sent to the node as shell and nothing is parsed here.

This module is the control plane's half: it turns those findings into the
doctor's vocabulary (``ok`` · ``warn`` · ``broken`` · ``unknown``) and the
operator's wording. The pre-flight maps the statuses onto its own.
``tests/test_run_backends.py`` holds the callers to reaching it through the run
backend's ``diagnose``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from spark_pulse.agent import checks as node_checks

#: Finding ids. The daemon's keeps the doctor's historical name on Docker.
DOCKER_DAEMON = "docker-daemon"
PODMAN_DAEMON = "podman-daemon"
NO_RUNTIME = "container-runtime"
GPU_ACCESS = "gpu-access"
PODMAN_SOCKET = "podman-socket"
SUBUID = "subuid"

#: Kinds, so a caller can place a finding without knowing every id.
KIND_DAEMON = "daemon"
KIND_GPU = "gpu"
KIND_HOST = "host"

DOCKER_ROOT = "/var/lib/docker"

#: The check names the runtime's own findings carry on the wire.
RUNTIME_CHECKS = (
    DOCKER_DAEMON,
    PODMAN_DAEMON,
    NO_RUNTIME,
    GPU_ACCESS,
    PODMAN_SOCKET,
    SUBUID,
)


@dataclass(frozen=True)
class RuntimeFinding:
    """One thing about the runtime, in the doctor's vocabulary."""

    check: str
    kind: str
    title: str
    status: str  # ok | warn | broken | unknown
    detail: str
    remedy: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RuntimeReport:
    """Every finding for one node, and where its runtime keeps images."""

    runtime: str  # docker | podman | unknown
    findings: list[RuntimeFinding]
    storage_root: str = ""

    def of_kind(self, kind: str) -> list[RuntimeFinding]:
        return [f for f in self.findings if f.kind == kind]


def unasked(label: str, reason: str, outdated: bool = False) -> RuntimeReport:
    """The report for a node that could not be asked: unknown, never ok."""
    if outdated:
        detail = (
            f"the agent on {label} is too old to report its container runtime "
            f"({reason})"
        )
        remedy = "Update the agent on that node, then ask again."
    else:
        detail = f"could not ask {label} about its container runtime: {reason}"
        remedy = "Fix reachability first; this check has nothing to say until then."
    return RuntimeReport(
        "unknown",
        [
            RuntimeFinding(
                NO_RUNTIME,
                KIND_DAEMON,
                "Container runtime",
                "unknown",
                detail,
                remedy,
            ),
            RuntimeFinding(
                GPU_ACCESS,
                KIND_GPU,
                "GPU access",
                "unknown",
                f"could not ask {label} how a container reaches the GPU",
            ),
        ],
    )


def report_from(reply: node_checks.NodeChecks, label: str) -> RuntimeReport:
    """The runtime's findings out of a ``CheckNode`` reply."""
    findings = [
        _render(finding, label)
        for finding in reply.findings
        if finding.check in RUNTIME_CHECKS
    ]
    return RuntimeReport(reply.runtime or "unknown", findings, reply.storage_root)


# ── Wording ──────────────────────────────────────────────────────────────────


def _render(finding: node_checks.Finding, label: str) -> RuntimeFinding:
    renderer = _RENDERERS.get(finding.reason)
    if renderer is None:
        # A reason this control plane has no text for: say so, never drop it.
        return RuntimeFinding(
            finding.check,
            finding.kind,
            finding.check,
            finding.status,
            f"{label} reported {finding.reason}",
            data=dict(finding.readings),
        )
    return renderer(finding, label)


def _make(
    finding: node_checks.Finding,
    title: str,
    detail: str,
    remedy: str = "",
    data: dict[str, Any] | None = None,
) -> RuntimeFinding:
    return RuntimeFinding(
        finding.check,
        finding.kind,
        title,
        finding.status,
        detail,
        remedy,
        data if data is not None else {},
    )


def _docker_responding(f: node_checks.Finding, label: str) -> RuntimeFinding:
    version = f.get("version", "")
    return _make(
        f,
        "Docker",
        f"Docker {version} responding",
        data={"version": version, "root": f.get("root", "")},
    )


#: The one Podman release that cannot start a GPU engine for a rootless user:
#: it marks every CDI mount ``ridmap`` when the container has a user namespace
#: of its own, which is what the agent always asks for (``keep-id``), and the
#: kernel refuses an idmapped mount to an unprivileged user (podman#30233,
#: reverted in 6.2.1).
PODMAN_BROKEN_FOR_GPU = (6, 2, 0)


def _version_tuple(version: str) -> tuple[int, ...]:
    """``6.2.0`` and ``6.2.0-dev`` as ``(6, 2, 0)``; ``()`` when it is not one."""
    head = str(version or "").strip().split("-", 1)[0].split("+", 1)[0]
    try:
        return tuple(int(part) for part in head.split("."))
    except ValueError:
        return ()


def podman_cannot_start_gpu(version: str, rootless: bool) -> bool:
    """Whether this Podman is the release that fails every rootless GPU start."""
    return bool(rootless) and _version_tuple(version) == PODMAN_BROKEN_FOR_GPU


def _podman_responding(f: node_checks.Finding, label: str) -> RuntimeFinding:
    mode = "rootless" if f.get("rootless") else "rootful"
    if podman_cannot_start_gpu(str(f.get("version") or ""), bool(f.get("rootless"))):
        return RuntimeFinding(
            f.check,
            f.kind,
            "Podman",
            "broken",
            f"Podman {f.get('version')} responding (rootless), and it cannot "
            f"start an engine that gets the GPU on {label}: every start fails "
            "with a mount_setattr / MOUNT_ATTR_IDMAP error (podman#30233)",
            "Upgrade Podman to 6.2.1 or later on the node.",
            {
                "version": f.get("version", ""),
                "rootless": True,
                "root": f.get("root", ""),
            },
        )
    return _make(
        f,
        "Podman",
        f"Podman {f.get('version') or '?'} responding ({mode})",
        data={
            "version": f.get("version", ""),
            "rootless": bool(f.get("rootless")),
            "root": f.get("root", ""),
        },
    )


_TOOLKIT_TITLE = "NVIDIA container toolkit"


def _toolkit_data(f: node_checks.Finding) -> dict[str, Any]:
    return {
        "runtimes": list(f.get("runtimes", [])),
        "hook": bool(f.get("hook")),
        "cdi_specs": list(f.get("cdi_specs", [])),
    }


def _gpu_hook(f: node_checks.Finding, label: str) -> RuntimeFinding:
    runtime = f.get("runtime", "")
    return _make(
        f,
        _TOOLKIT_TITLE,
        "nvidia-container-runtime-hook is installed, which is what --gpus all "
        "uses" + (f"; runtime {runtime} is registered as well" if runtime else ""),
        data=_toolkit_data(f),
    )


def _gpu_runtime(f: node_checks.Finding, label: str) -> RuntimeFinding:
    runtimes = list(f.get("runtimes", []))
    return _make(
        f,
        _TOOLKIT_TITLE,
        f"registered as a Docker runtime ({', '.join(runtimes)})",
        data=_toolkit_data(f),
    )


def _gpu_cdi(f: node_checks.Finding, label: str) -> RuntimeFinding:
    cdi = list(f.get("cdi_specs", []))
    return _make(
        f,
        _TOOLKIT_TITLE,
        f"{len(cdi)} CDI device spec(s) present ({', '.join(cdi[:3])})",
        data=_toolkit_data(f),
    )


def _gpu_none(f: node_checks.Finding, label: str) -> RuntimeFinding:
    runtimes = list(f.get("runtimes", []))
    return _make(
        f,
        _TOOLKIT_TITLE,
        f"no way for a container to reach the GPU on {label}: no "
        "nvidia-container-runtime-hook on PATH, no CDI specs, and no nvidia "
        f"runtime registered (runtimes: {', '.join(runtimes) or 'none'})",
        "Every container this stack starts asks for --gpus all, which fails "
        "without it. On the node: install nvidia-container-toolkit, then "
        "sudo nvidia-ctk runtime configure --runtime=docker && "
        "sudo systemctl restart docker.",
        _toolkit_data(f),
    )


def _gpu_runtimes_unreadable(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        _TOOLKIT_TITLE,
        f"could not read Docker's runtimes on {label}",
        "Fix the Docker check first; the toolkit is registered with the "
        "daemon, so an unreachable daemon cannot be asked.",
    )


def _gpu_podman_cdi(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        "GPU access",
        f"CDI names the GPU; engines get {f.get('chosen', '')}",
        data={"cdi_devices": list(f.get("cdi_devices", []))},
    )


def _gpu_podman_no_cdi(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        "GPU access",
        f"no CDI spec on {label} names a GPU, and Podman reaches a GPU only "
        "through CDI: an engine would start without one",
        "On the node: sudo nvidia-ctk cdi generate "
        "--output=/etc/cdi/nvidia.yaml (nvidia-container-toolkit provides "
        "nvidia-ctk).",
        {"cdi_devices": list(f.get("cdi_devices", []))},
    )


def _socket_enabled(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        "Podman socket",
        "podman.socket is enabled for the agent's user",
    )


def _socket_not_enabled(f: node_checks.Finding, label: str) -> RuntimeFinding:
    state = f.get("state", "")
    return _make(
        f,
        "Podman socket",
        f"podman.socket is {state or 'not enabled'} for the agent's user on "
        f"{label}: it answers now, and after a reboot the agent finds no daemon",
        "On the node, as the agent's user: systemctl --user enable --now "
        "podman.socket",
    )


def _socket_unasked(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(f, "Podman socket", f"could not ask {label}")


def _subuid_ok(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(f, "Subordinate ids", "the agent's user has subuid and subgid ranges")


def _subuid_missing(f: node_checks.Finding, label: str) -> RuntimeFinding:
    files = ", ".join(f.get("files", []))
    return _make(
        f,
        "Subordinate ids",
        f"the agent's user on {label} has no range in {files}, and rootless "
        "Podman cannot create a container without one",
        "On the node: sudo usermod --add-subuids 100000-165535 "
        "--add-subgids 100000-165535 <user>, then podman system migrate.",
    )


def _no_runtime(f: node_checks.Finding, label: str) -> RuntimeFinding:
    sockets = list(f.get("sockets", []))
    podman = [s for s in sockets if s.endswith("/podman/podman.sock")]
    if podman:
        detail = (
            f"the agent on {label} reached no daemon, and a Podman socket "
            f"exists at {podman[0]}: nothing answered on it"
        )
        remedy = (
            "On the node, as the agent's user: systemctl --user enable --now "
            "podman.socket, then restart the agent"
        )
    elif sockets:
        detail = (
            f"the agent on {label} reached no daemon on "
            f"{', '.join(sockets)}: it is down, or not readable by the "
            "agent's user"
        )
        remedy = (
            "Start the daemon on that machine, or give the agent's user "
            "access to it; restarting it from here would kill whatever it "
            "is still running"
        )
    else:
        detail = (
            f"the agent on {label} reached no container daemon, and no "
            "Docker or Podman socket exists there"
        )
        remedy = (
            "Install Docker Engine, or Podman with podman.socket enabled "
            "for the agent's user"
        )
    return _make(f, "Container runtime", detail, remedy, {"sockets": sockets})


def _gpu_unknown_runtime(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        "GPU access",
        f"could not tell how a container reaches the GPU on {label}",
        "Fix the container runtime first.",
    )


def _runtime_timeout(f: node_checks.Finding, label: str) -> RuntimeFinding:
    seconds = f.get("seconds", "")
    return _make(
        f,
        "Container runtime",
        f"the container daemon on {label} did not answer in time"
        + (f" ({seconds}s)" if seconds else "")
        + "; it may be busy or hung, which is not the same as absent",
        "Ask again; if it keeps timing out, check the daemon on that machine "
        "(systemctl status docker, or podman.socket for rootless Podman).",
    )


def _gpu_runtime_timeout(f: node_checks.Finding, label: str) -> RuntimeFinding:
    return _make(
        f,
        "GPU access",
        f"could not tell how a container reaches the GPU on {label}: its "
        "container daemon did not answer in time",
    )


_RENDERERS = {
    "docker.responding": _docker_responding,
    "podman.responding": _podman_responding,
    "gpu_access.hook": _gpu_hook,
    "gpu_access.runtime": _gpu_runtime,
    "gpu_access.cdi": _gpu_cdi,
    "gpu_access.none": _gpu_none,
    "gpu_access.runtimes_unreadable": _gpu_runtimes_unreadable,
    "gpu_access.podman_cdi": _gpu_podman_cdi,
    "gpu_access.podman_no_cdi": _gpu_podman_no_cdi,
    "podman_socket.enabled": _socket_enabled,
    "podman_socket.not_enabled": _socket_not_enabled,
    "podman_socket.unasked": _socket_unasked,
    "subuid.ok": _subuid_ok,
    "subuid.missing": _subuid_missing,
    "runtime.none": _no_runtime,
    "runtime.timeout": _runtime_timeout,
    "gpu_access.runtime_timeout": _gpu_runtime_timeout,
    "gpu_access.unknown_runtime": _gpu_unknown_runtime,
}
