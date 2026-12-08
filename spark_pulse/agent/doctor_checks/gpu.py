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
reads itself. The same Xid reaches both, so two sightings of one code within a
minute of each other are one error.

Critical Xids are the ones NVIDIA's Xid catalogue answers with a GPU reset
or support (read 2026-12-08, https://docs.nvidia.com/deploy/xid-errors/
analyzing-xid-catalog.html): 48 (double-bit ECC), 62 (internal micro-controller
halt), 64 (memory remapping failure), 79 (GPU fell off the bus), 95
(uncontained memory error), 119 (GSP RPC timeout), 120 (GSP error) and 140
(unrecoverable ECC error escape). Left out on purpose: 94, a *contained*
memory error, which the catalogue answers with restarting the affected
application and a reset "when convenient" (a warning with that hint); 63, a
remap that resets at the next opportunity; 74, an NVLink error, which a Spark
(no NVLink) does not raise and whose action is only to report it; 61, listed as
applying to no GPU family. Everything else is the application's own fault: a
warning. Critical is ``broken``, the rest ``warn``, none ``ok``.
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
CRITICAL_XIDS = frozenset({48, 62, 64, 79, 95, 119, 120, 140})

#: Xids that are a warning with a specific hint, not the generic one.
CONTAINED_ECC_XID = 94

#: Two sightings of one Xid code this close are one error: the journal's stamp
#: and the stored event's differ by seconds, and either can fall either side of
#: a minute boundary.
XID_MATCH_SECONDS = 60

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


def _specs(reads: Reads) -> list[tuple[str, str]]:
    """``(path, driver version)`` for each NVIDIA CDI spec the agent found."""
    found = []
    for item in reads.listing("cdi_specs"):
        path, _, version = item.partition("|")
        found.append((path, version.strip()))
    return found


def evaluate_toolkit(reads: Reads, ctx: CheckContext) -> Finding:
    version = reads.text("ctk_version").strip()
    driver = reads.text("driver").strip()
    specs = _specs(reads)
    if not reads.flag("ctk_present"):
        return Finding(
            "gpu-toolkit",
            "unknown",
            "nvidia-ctk was not found on the agent's PATH or in the usual "
            "install places, so the toolkit and its CDI spec cannot be read; "
            "the container runtime may carry its own GPU hook",
        )
    if reads.flag("ctk_timed_out"):
        return Finding(
            "gpu-toolkit",
            "unknown",
            "nvidia-ctk is there but did not answer in time, so the toolkit "
            "version could not be read",
        )
    stale = [(p, v) for p, v in specs if v and driver and v != driver]
    if stale:
        named = "; ".join(
            f"{p} was generated for driver {v} but driver {driver} is loaded"
            for p, v in stale
        )
        return Finding(
            "gpu-toolkit",
            "warn",
            f"the CDI spec is stale: {named}",
            verdict=NEEDS_HUMAN,
            remedy="regenerate it on that machine: sudo nvidia-ctk cdi generate "
            f"--output={stale[0][0]}",
        )
    detail = f"toolkit {version or 'version not reported'}"
    if specs:
        detail += ", CDI " + ", ".join(
            f"{p}" + (f" for driver {v}" if v else "") for p, v in specs
        )
    else:
        detail += ", no CDI spec written"
    return Finding("gpu-toolkit", "ok", detail)


# -- persistence -----------------------------------------------------------


#: The ``Finding.reading`` of a driver that says persistence mode is off.
PERSISTENCE_DISABLED = "persistence_disabled"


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
            reading=PERSISTENCE_DISABLED,
            remedy="on that machine: sudo systemctl enable --now "
            "nvidia-persistenced.service (it survives a reboot), or, on a node "
            "without that unit, sudo nvidia-smi -pm 1",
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
    """Every Xid of the current boot by code. The two sources see the same
    errors, so a stored event and a log line of one code within
    ``XID_MATCH_SECONDS`` of each other are one error (neither source can have
    invented one, and either may have missed some). Stored events from before
    the node booted are dropped: the GPU they describe has been reset since."""
    boot = reads.get("boot_epoch") or 0
    stored: dict[int, list[float]] = defaultdict(list)
    logged: dict[int, list[float]] = defaultdict(list)
    for code, epoch in ctx.stored_xids or ():
        if epoch >= boot:
            stored[code].append(epoch)
    for item in reads.listing("xid_events"):
        code, _, stamp = item.partition("|")
        epoch = _epoch_of(stamp)
        if code.isdigit() and epoch is not None and epoch >= boot:
            logged[int(code)].append(epoch)
    by_code: dict[int, list[float]] = {}
    for code in {*stored, *logged}:
        spare = sorted(logged.get(code, []))
        times: list[float] = []
        for seen in sorted(stored.get(code, [])):
            near = min(
                (t for t in spare if abs(t - seen) <= XID_MATCH_SECONDS),
                key=lambda t: abs(t - seen),
                default=None,
            )
            if near is None:
                times.append(seen)
            else:
                spare.remove(near)
                times.append(near)
        times.extend(spare)
        by_code[code] = times
    return by_code


def evaluate_xid(reads: Reads, ctx: CheckContext) -> Finding:
    found = merged_xids(reads, ctx)
    log_read = reads.flag("xid_read")
    if not found:
        if log_read:
            if ctx.stored_xids is None:
                return Finding(
                    "gpu-xid",
                    "ok",
                    "no Xid error in the kernel log in 24 h; the stored events "
                    "could not be read, so only the log was checked",
                )
            return Finding(
                "gpu-xid",
                "ok",
                "no Xid error in the kernel log or in the stored events in 24 h",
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
    if not critical and CONTAINED_ECC_XID in found:
        return Finding(
            "gpu-xid",
            "warn",
            detail,
            verdict=NEEDS_HUMAN,
            remedy="Xid 94 is a contained memory error: restart the application "
            "that hit it and reset the GPU when convenient",
        )
    if critical:
        return Finding(
            "gpu-xid",
            "broken",
            detail,
            verdict=NEEDS_HUMAN,
            remedy="NVIDIA's catalogue answers "
            + ", ".join(f"Xid {c}" for c in critical)
            + " with a GPU reset or support: stop the runs on this node, reset "
            "the GPU (a reboot does it), and contact support if it returns; see "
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
