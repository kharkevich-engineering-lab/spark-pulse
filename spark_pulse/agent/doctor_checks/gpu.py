"""The GPU stack: driver, toolkit and CDI spec, persistence mode and Xid errors (#268).

The agent takes the readings (``gpu`` and ``gpu_xid`` in
``agent/src/executor/checks/diagnose.rs``: ``nvidia-smi``, ``nvidia-ctk`` and
``journalctl -k`` as argv, the CDI spec and ``/proc/driver/nvidia`` as files)
and this module words them. Two rules run through it:

* ``[N/A]`` is *not reported*. A GB10 declines to report its memory and may
  decline persistence mode; an empty reading is never a zero and never a pass.
* Silence is not health. A kernel log the agent's user may not read, with no
  stored Xid event to go by, is ``unknown``.

Xid errors come from two sources, merged and counted once: the node events the
control plane already stores (``gpu.xid``, #254) and the kernel log the agent
reads itself. The same Xid reaches both, so an error is identified by its code
and the minute it happened in.

Critical Xids are the ones NVIDIA's catalogue gives as a lost GPU, a failed
uncorrectable-memory or firmware condition, or a link that went down: the GPU
fell off the bus (79), uncorrectable ECC (48, 94 and 95, 140), the
microcontroller halted or timed out (61, 62, 119, 120), an NVLink error (74).
A reboot or a GPU reset is what they ask for, so they are ``broken``; the rest
(an application's own fault, such as 13 or 31) are ``warn``. Source:
https://docs.nvidia.com/deploy/xid-errors/index.html
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from spark_pulse.agent.doctor_checks.model import (
    NEEDS_HUMAN,
    Check,
    CheckContext,
    Finding,
    Reads,
)

#: Xid codes that mean the GPU or its memory is not to be trusted.
CRITICAL_XIDS = frozenset({48, 61, 62, 74, 79, 94, 95, 119, 120, 140})

#: How far back the doctor looks, in seconds. The agent's journal read and the
#: stored-event filter both use this window.
XID_WINDOW_SECONDS = 24 * 3600


def _minute(epoch: float) -> int:
    return int(epoch // 60)


def _when(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _epoch_of(stamp: str) -> float | None:
    """The journal's ``short-iso`` stamp (``2026-12-07T10:00:00+0000``)."""
    for layout in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return datetime.strptime(stamp, layout).timestamp()
        except ValueError:
            continue
    return None


# -- driver ----------------------------------------------------------------


def evaluate_driver(reads: Reads, ctx: CheckContext) -> Finding:
    driver = reads.text("driver").strip()
    if not driver:
        return Finding(
            "gpu-driver",
            "unknown",
            "the node reports no NVIDIA driver (nvidia-smi absent or not "
            "answering, and no /proc/driver/nvidia/version)",
        )
    names = ", ".join(reads.listing("gpu_names"))
    return Finding(
        "gpu-driver", "ok", f"driver {driver}" + (f" ({names})" if names else "")
    )


# -- toolkit and CDI -------------------------------------------------------


def evaluate_toolkit(reads: Reads, ctx: CheckContext) -> Finding:
    version = reads.text("ctk_version").strip()
    driver = reads.text("driver").strip()
    spec_path = reads.text("cdi_path").strip()
    spec_driver = reads.text("cdi_driver").strip()
    if not reads.flag("ctk_present"):
        return Finding(
            "gpu-toolkit",
            "unknown",
            "nvidia-ctk is not installed, so the toolkit and its CDI spec "
            "cannot be read; the container runtime may carry its own GPU hook",
        )
    if spec_driver and driver and spec_driver != driver:
        return Finding(
            "gpu-toolkit",
            "warn",
            f"the CDI spec {spec_path} was generated for driver {spec_driver} "
            f"but driver {driver} is loaded",
            verdict=NEEDS_HUMAN,
            remedy="regenerate it on that machine: sudo nvidia-ctk cdi generate "
            f"--output={spec_path}",
        )
    detail = f"toolkit {version or 'version not reported'}"
    if spec_path:
        detail += f", CDI spec {spec_path}" + (
            f" for driver {spec_driver}" if spec_driver else ""
        )
    else:
        detail += ", no CDI spec written"
    return Finding("gpu-toolkit", "ok", detail)


# -- persistence -----------------------------------------------------------


def evaluate_persistence(reads: Reads, ctx: CheckContext) -> Finding:
    mode = reads.text("persistence")
    if mode == "enabled":
        return Finding("gpu-persistence", "ok", "persistence mode is enabled")
    if mode == "disabled":
        return Finding(
            "gpu-persistence",
            "warn",
            "persistence mode is disabled; the first use after idle may be "
            "slower while the driver loads again",
            verdict=NEEDS_HUMAN,
            remedy="advisory only: sudo nvidia-smi -pm 1 on that machine, if "
            "the first request after idle matters",
        )
    if mode == "not_reported":
        return Finding(
            "gpu-persistence",
            "unknown",
            "the driver does not report persistence mode on this GPU "
            "(nvidia-smi says N/A)",
        )
    return Finding(
        "gpu-persistence", "unknown", "the node did not report persistence mode"
    )


# -- Xid -------------------------------------------------------------------


def merged_xids(reads: Reads, ctx: CheckContext) -> dict[int, list[float]]:
    """Every Xid of the window by code, each (code, minute) once: the agent's
    kernel-log read and the stored node events are the same errors seen twice."""
    seen: set[tuple[int, int]] = set()
    by_code: dict[int, list[float]] = defaultdict(list)

    def add(code: int, epoch: float) -> None:
        key = (code, _minute(epoch))
        if key not in seen:
            seen.add(key)
            by_code[code].append(epoch)

    for event in ctx.stored_xids or ():
        add(*event)
    for item in reads.listing("xid_events"):
        code, _, stamp = item.partition("|")
        epoch = _epoch_of(stamp)
        if code.isdigit() and epoch is not None:
            add(int(code), epoch)
    return by_code


def evaluate_xid(reads: Reads, ctx: CheckContext) -> Finding:
    found = merged_xids(reads, ctx)
    log_read = reads.flag("xid_read")
    if not found:
        if log_read:
            stored = "" if ctx.stored_xids is None else " or in the stored events"
            return Finding(
                "gpu-xid", "ok", f"no Xid error in the kernel log{stored} in 24 h"
            )
        why = reads.text("xid_problem").strip()
        return Finding(
            "gpu-xid",
            "unknown",
            "the kernel log is not readable by the agent's user"
            + (f" ({why})" if why else "")
            + " and no Xid event is stored for this node",
            remedy="put the agent's user in the adm group (or systemd-journal) "
            "so it can read the kernel log",
            verdict=NEEDS_HUMAN,
        )
    parts = []
    for code in sorted(found, key=lambda c: (c not in CRITICAL_XIDS, c)):
        times = found[code]
        parts.append(f"Xid {code} x{len(times)} (newest {_when(max(times))})")
    detail = ", ".join(parts) + " in the last 24 h"
    if reads.flag("xid_truncated"):
        detail += "; the kernel log read was cut short, so there may be more"
    critical = sorted(c for c in found if c in CRITICAL_XIDS)
    if critical:
        return Finding(
            "gpu-xid",
            "broken",
            detail,
            verdict=NEEDS_HUMAN,
            remedy="an Xid of this kind means the GPU or its memory misbehaved: "
            "stop the runs on this node and reboot it; if it returns, see "
            "https://docs.nvidia.com/deploy/xid-errors/index.html",
        )
    return Finding(
        "gpu-xid",
        "warn",
        detail,
        verdict=NEEDS_HUMAN,
        remedy="these usually come from the application that was running; see "
        "https://docs.nvidia.com/deploy/xid-errors/index.html",
    )


GPU_CHECKS: tuple[Check, ...] = (
    Check("gpu-driver", "gpu", "light", "gpu", evaluate_driver),
    Check("gpu-toolkit", "gpu", "light", "gpu", evaluate_toolkit),
    Check("gpu-persistence", "gpu", "light", "gpu", evaluate_persistence),
    Check("gpu-xid", "gpu", "full", "gpu_xid", evaluate_xid),
)
