"""The host: time sync, the model disk, the container runtime's storage, swap and
the NVMe drive (#270).

The agent takes the readings (``time_sync``, ``storage``, ``swap`` and ``nvme``
in ``agent/src/executor/checks/diagnose.rs``: ``/proc/swaps``, ``/proc/vmstat``,
``statvfs`` and ``/sys/class/nvme`` as files and syscalls; ``timedatectl`` and
the runtime's ``info`` as one argv each, the two things no file answers) and this
module words them. Four rules run through it:

* Silence is not health. A source the agent could not read is ``unknown``, never
  ``ok``: an empty file, a missing hwmon entry and a daemon that does not answer
  are each named.
* The doctor never deletes data, so a full disk is ``warn`` and
  ``needs-a-human-on-that-machine``, and so is swap activity.
* Time sync is the one fix here the doctor makes: an unsynchronised clock with
  the node's time service switched off is ``fixable-here`` through the helper's
  ``SetTimeSync`` (then SSH with sudo, then the printed line). An unsynchronised
  clock with the service on is the network's, and a person's.
* Nothing here is a model of the hardware beyond what the sources say. The NVMe
  SMART log needs ``CAP_SYS_ADMIN``, so health beyond state and temperature is a
  line for a human (``sudo nvme smart-log``), not a helper action.
"""

from __future__ import annotations

from spark_pulse.agent.doctor_checks.model import (
    EVERY_SYSTEM,
    FIXABLE,
    LOW_DISK_BYTES,
    NEEDS_DECISION,
    NEEDS_HUMAN,
    Check,
    CheckContext,
    Finding,
    Reads,
    Row,
)

GIB = 1024**3

#: The line a person runs, and the remedy the ``set-time-sync`` repair row
#: recognises its finding by.
TIME_SYNC_REMEDY = "sudo timedatectl set-ntp true"

#: The storage drivers a container runtime is expected to use. Docker's
#: containerd image store (the default of a fresh Docker 29) names the same
#: overlay snapshotter ``overlayfs``; Podman names its own ``overlay``.
EXPECTED_DRIVERS = {
    "docker": ("overlay2", "overlayfs"),
    "podman": ("overlay",),
}

#: Fewer free inodes than this, or than 1% of the filesystem's, and a pull or a
#: download fails with "no space left on device" with bytes to spare.
LOW_INODES = 20_000
LOW_INODE_FRACTION = 0.01

#: Pages swapped in and out between two readings that make swapping "active":
#: about 4 MiB. Less is the kernel tidying, not a node under pressure.
SWAP_ACTIVITY_PAGES = 1000

#: The same over a gap of minutes, as a rate (100 KiB/s): a few MiB written out
#: once between two sweeps is not a node that is swapping.
SWAP_PAGES_PER_SECOND = 25

#: A time service that started (or a node that booted) this recently has not
#: had its first sync yet: that is waiting, not broken.
FIRST_SYNC_GRACE_SECONDS = 600

#: Controller states the kernel passes through on its way to ``live`` or away
#: from it. Only ``dead`` is a controller that gave up.
TRANSIENT_NVME_STATES = frozenset(
    {"resetting", "connecting", "new", "deleting", "deleting (no IO)"}
)

#: Within this many degrees of the drive's own critical limit.
NVME_MARGIN_C = 5.0


# -- time-sync -------------------------------------------------------------


def evaluate_time_sync(reads: Reads, ctx: CheckContext) -> Finding:
    if not reads.flag("read"):
        why = reads.text("problem").strip() or "timedatectl did not answer"
        return Finding(
            "time-sync",
            "unknown",
            f"the node's time sync could not be read: {why}",
        )
    synchronized = reads.text("synchronized")
    service = reads.text("ntp")
    if synchronized == "yes":
        tail = (
            ", and the time service is on"
            if service == "yes"
            else (
                ", though timedatectl's NTP switch reads off (some other time "
                "service may be disciplining the clock)"
                if service == "no"
                else ""
            )
        )
        return Finding("time-sync", "ok", f"the clock is synchronised{tail}")
    other = reads.text("other_service").strip()
    if other:
        # Another time service is in charge: timedatectl's switch is about
        # systemd-timesyncd, and switching that on beside it would make two.
        return Finding(
            "time-sync",
            "broken",
            f"the clock is not synchronised and {other} is the node's time "
            "service, so timedatectl's NTP switch is not the one to change",
            verdict=NEEDS_HUMAN,
            remedy=f"check that {other} can reach its time sources "
            f"(chronyc sources, or journalctl -u {other}); leave "
            "systemd-timesyncd off",
        )
    uptime = reads.get("uptime_seconds")
    if (
        service == "no"
        and isinstance(uptime, int)
        and uptime < FIRST_SYNC_GRACE_SECONDS
    ):
        return Finding(
            "time-sync",
            "warn",
            f"waiting for the first sync: the node booted {uptime}s ago and the "
            "clock is not synchronised yet",
        )
    if service == "no":
        return Finding(
            "time-sync",
            "broken",
            "the clock is not synchronised and the node's time service is "
            "switched off, so it drifts: certificates are issued against the "
            "control plane's clock",
            verdict=FIXABLE,
            remedy=TIME_SYNC_REMEDY,
        )
    ages = [
        int(v)
        for v in (reads.get("uptime_seconds"), reads.get("service_age_seconds"))
        if isinstance(v, int)
    ]
    if service == "yes" and ages and min(ages) < FIRST_SYNC_GRACE_SECONDS:
        return Finding(
            "time-sync",
            "warn",
            f"waiting for the first sync: the time service started {min(ages)}s "
            "ago and the clock is not synchronised yet",
        )
    state = "is on" if service == "yes" else "could not be read"
    return Finding(
        "time-sync",
        "broken",
        f"the clock is not synchronised although the node's time service {state}: "
        "it cannot reach its time source",
        verdict=NEEDS_HUMAN,
        remedy="check that the node can reach its NTP servers (its network, "
        "DNS and firewall): journalctl -u systemd-timesyncd, or chronyc sources",
    )


# -- model-disk ------------------------------------------------------------

#: The two places bytes land, by the subject the agent names them with.
_PLACES = (
    ("hf-cache", "the Hugging Face cache"),
    ("engine-root", "the container runtime's root"),
)


def _gib(value: int) -> str:
    return f"{value / GIB:.1f} GiB"


def _judge_place(label: str, row: Row) -> tuple[str, str]:
    """``(status, words)`` for one filesystem row."""
    values = row.values
    free = values.get("free_bytes")
    if row.status != "ok" or not isinstance(free, int):
        why = f" ({values.get('path')})" if values.get("path") else ""
        return "unknown", f"{label}{why} could not be measured"
    where = str(values.get("path", ""))
    where = "" if values.get("exact", True) else f" (measured at {where})"
    problems = []
    if free < LOW_DISK_BYTES:
        problems.append(f"{_gib(free)} free, under {LOW_DISK_BYTES // GIB} GiB")
    total_inodes = values.get("total_inodes")
    free_inodes = values.get("free_inodes")
    inodes = ""
    if isinstance(total_inodes, int) and total_inodes > 0:
        # Zero inodes is a filesystem that keeps no table (btrfs, zfs): not
        # reported, so not judged.
        if isinstance(free_inodes, int) and (
            free_inodes < LOW_INODES or free_inodes < total_inodes * LOW_INODE_FRACTION
        ):
            problems.append(f"{free_inodes} inodes free")
        inodes = f", {free_inodes} inodes free"
    if problems:
        return "warn", f"{label}{where}: {', '.join(problems)}"
    return "ok", f"{label}{where}: {_gib(free)} free{inodes}"


def evaluate_model_disk(reads: Reads, ctx: CheckContext) -> Finding:
    rows = {r.subject: r for r in reads.rows_of("fs")}
    judged: list[tuple[str, str]] = []
    for subject, label in _PLACES:
        if subject == "engine-root" and ctx.system == "darwin":
            continue  # no container runtime, so no root of one
        row = rows.get(subject)
        if row is None:
            if subject == "engine-root":
                why = reads.text("problem").strip() or "the runtime named no root"
                judged.append(("unknown", f"{label} is not known: {why}"))
            else:
                judged.append(("unknown", f"{label} was not measured (no home)"))
            continue
        judged.append(_judge_place(label, row))
    detail = "; ".join(words for _, words in judged)
    statuses = [s for s, _ in judged]
    if "warn" in statuses:
        return Finding(
            "model-disk",
            "warn",
            detail + ": a model download or an image pull will fail here",
            verdict=NEEDS_HUMAN,
            remedy="free space on that machine, or move the cache or the "
            "runtime's root to a larger disk; the doctor does not delete "
            "anybody's data (the Models and Library pages remove models and "
            "caches)",
        )
    if "unknown" in statuses:
        return Finding("model-disk", "unknown", detail)
    return Finding("model-disk", "ok", detail)


# -- docker-storage --------------------------------------------------------


def evaluate_docker_storage(reads: Reads, ctx: CheckContext) -> Finding:
    runtime = reads.text("runtime")
    if not runtime:
        why = reads.text("problem").strip() or "no container runtime answered"
        return Finding("docker-storage", "unknown", f"storage not read: {why}")
    driver = reads.text("driver")
    if not reads.flag("driver_read") or not driver:
        why = reads.text("problem").strip() or "it printed no driver"
        return Finding(
            "docker-storage",
            "unknown",
            f"{runtime} did not report its storage driver: {why}",
        )
    expected = EXPECTED_DRIVERS.get(runtime, ())
    if driver in expected:
        return Finding("docker-storage", "ok", f"{runtime} stores layers with {driver}")
    wanted = " or ".join(expected) if expected else "an overlay driver"
    return Finding(
        "docker-storage",
        "warn",
        f"{runtime} stores layers with {driver}, not {wanted}: engine images "
        "are large and layered, and this driver copies or is slow where "
        "overlay shares",
        verdict=NEEDS_HUMAN,
        remedy=(
            "switch the runtime to overlay2 (Docker: storage-driver in "
            "/etc/docker/daemon.json, then restart it); images and containers held "
            "by the old driver are not visible afterwards and are pulled again"
            if runtime == "docker"
            else "switch the runtime's storage driver to overlay on that machine "
            "(storage.conf); images held by the old driver are pulled again"
        ),
    )


# -- swap ------------------------------------------------------------------

SWAP_REMEDY = (
    "memory is short on this node and the GPU shares it: lower a run's GPU "
    "memory fraction or stop one"
)

#: ``vm.swappiness`` above this lets the kernel swap an engine out while it
#: still holds file cache it could drop: what the clean-up sets it to.
SWAPPINESS_TARGET = 10

#: The share of the last ten seconds, in percent, every task was stopped waiting
#: on memory from which swapping is no longer just pages moving.
SWAP_STALL_PERCENT = 5.0


def _swap_stall(reads: Reads) -> str:
    """Whether anything waits for the swapping, from memory pressure
    (``full avg10``); empty when the node did not say."""
    raw = reads.get("stall_full_avg10")
    try:
        stalled = float(str(raw))
    except ValueError:
        return ""
    if stalled >= SWAP_STALL_PERCENT:
        return (
            f". Work was stopped waiting on memory for {stalled:.0f}% of the last "
            "10 s: a node freezes this way"
        )
    return ". Nothing was held up by it in the last 10 s"


def _swap_readings(reads: Reads) -> dict[str, float] | None:
    if not reads.flag("counters_read"):
        return None
    swapped_in, swapped_out = reads.get("pswpin"), reads.get("pswpout")
    if not isinstance(swapped_in, int) or not isinstance(swapped_out, int):
        return None
    return {"pswpin": float(swapped_in), "pswpout": float(swapped_out)}


def evaluate_swap(reads: Reads, ctx: CheckContext) -> Finding:
    if not reads.flag("swaps_read"):
        return Finding("swap", "unknown", "the node's swap areas could not be read")
    total = int(reads.get("total_kb") or 0)
    used = int(reads.get("used_kb") or 0)
    now = _swap_readings(reads)
    note = (
        ""
        if now is not None
        else "; the kernel's swap counters could not be read, so activity is unknown"
    )

    def finding(status: str, detail: str, **extra: object) -> Finding:
        return Finding("swap", status, detail + note, readings=now, **extra)  # type: ignore[arg-type]

    before = ctx.previous
    moved: tuple[float, float] | None = None
    since = "since the last reading"
    threshold = float(SWAP_ACTIVITY_PAGES)
    if now is not None and before and "pswpin" in before and "pswpout" in before:
        moved = (now["pswpin"] - before["pswpin"], now["pswpout"] - before["pswpout"])
        # Over the minutes between two sweeps it is the rate that says it.
        threshold = max(threshold, SWAP_PAGES_PER_SECOND * (ctx.previous_age or 0))
    else:
        # No stored baseline: the agent sampled the counters twice itself,
        # a few seconds apart, within this one read (an on-demand run).
        gap = reads.get("sample_seconds")
        delta_in, delta_out = reads.get("pswpin_delta"), reads.get("pswpout_delta")
        if (
            isinstance(gap, int)
            and isinstance(delta_in, int)
            and isinstance(delta_out, int)
        ):
            moved = (float(delta_in), float(delta_out))
            since = f"in the {gap} s this read watched"
    if moved is not None:
        moved_in, moved_out = moved
        if moved_in < 0 or moved_out < 0:
            return finding(
                "unknown",
                "a swap counter went backwards (the node rebooted since the "
                "last reading), so there is nothing to compare",
            )
        if moved_in + moved_out >= threshold:
            swappiness = reads.get("swappiness")
            lower = isinstance(swappiness, int) and swappiness > SWAPPINESS_TARGET
            return finding(
                "warn",
                f"the node is swapping: {int(moved_in)} pages in and "
                f"{int(moved_out)} out {since}, with "
                f"{used // 1024} MiB of swap in use" + _swap_stall(reads),
                verdict=NEEDS_DECISION if lower else NEEDS_HUMAN,
                remedy=(
                    f"apply Swappiness under Node clean-up (now {swappiness}): the "
                    "kernel then drops file cache before it swaps an engine out. "
                    "If the swapping goes on, " + SWAP_REMEDY
                    if lower
                    else SWAP_REMEDY
                ),
            )
        quiet = (
            f"only {int(moved_in + moved_out)} pages swapped"
            if moved_in + moved_out
            else "no swapping"
        )
        return finding(
            "ok",
            (
                f"{quiet} {since} ({used // 1024} MiB of "
                f"{total // 1024} MiB in use)"
                if total
                else "no swap is configured, and nothing was swapped"
            ),
        )
    if not total:
        return finding("ok", "no swap is configured")
    return finding(
        "ok",
        f"{used // 1024} MiB of {total // 1024} MiB of swap in use; no earlier "
        "reading to compare activity with",
    )


# -- nvme-health -----------------------------------------------------------


def _judge_drive(row: Row) -> tuple[str, str]:
    """``(status, words)`` for one controller: ``broken`` for ``dead`` or the
    drive's own alarm, ``warn`` for a transient state (``resetting``,
    ``connecting``), ``warn`` within a few degrees of its
    critical limit, ``unknown`` for what its sysfs entry would not say."""
    values = row.values
    name = row.subject
    model = str(values.get("model", "")).strip()
    label = f"{name} ({model})" if model else name
    state = str(values.get("state", "")).strip()
    if not values.get("state_read") or not state:
        return "unknown", f"{label}: its state could not be read"
    temp, crit = values.get("temp_c"), values.get("crit_c")
    alarm = values.get("alarm")
    if state == "dead":
        return "broken", f"{label} is dead, not live"
    if state in TRANSIENT_NVME_STATES:
        # The driver is resetting or reconnecting the controller: it may be
        # back at the next reading, so this is not a verdict on the drive.
        return "warn", f"{label} is {state}, not live yet"
    if state != "live":
        return "unknown", f"{label} reports the state {state}, which is not known"
    if alarm == 1:
        return "broken", f"{label} raises its temperature alarm"
    if not isinstance(temp, (int, float)):
        return "unknown", f"{label}: its temperature could not be read"
    if not isinstance(crit, (int, float)):
        return "ok", f"{label} is live at {temp:.0f} C (no critical limit reported)"
    if temp >= crit - NVME_MARGIN_C:
        return (
            "warn",
            f"{label} is at {temp:.0f} C, within {NVME_MARGIN_C:.0f} C of its "
            f"critical limit ({crit:.0f} C)",
        )
    return "ok", f"{label} is live at {temp:.0f} C (critical {crit:.0f} C)"


def evaluate_nvme(reads: Reads, ctx: CheckContext) -> Finding | None:
    if not reads.flag("listed"):
        why = reads.text("problem").strip() or "it could not be listed"
        return Finding("nvme-health", "unknown", f"/sys/class/nvme: {why}")
    drives = reads.rows_of("controller")
    if not reads.flag("present") or not drives:
        # The kernel lists no NVMe controller: nothing to look at, not a pass.
        return None
    judged = [(_judge_drive(r), r.subject) for r in drives]
    detail = "; ".join(words for (_, words), _ in judged)
    broken = [name for (status, _), name in judged if status == "broken"]
    warned = [name for (status, _), name in judged if status == "warn"]
    status = (
        "broken"
        if broken
        else (
            "warn"
            if warned
            else "unknown" if any(s == "unknown" for (s, _), _ in judged) else "ok"
        )
    )
    if status in ("broken", "warn"):
        target = (broken or warned)[0]
        return Finding(
            "nvme-health",
            status,
            detail,
            verdict=NEEDS_HUMAN,
            remedy=f"read the drive's own health on that machine: sudo nvme "
            f"smart-log /dev/{target} (critical_warning, percentage_used, "
            "media_errors); the doctor cannot, it takes CAP_SYS_ADMIN",
        )
    return Finding("nvme-health", status, detail)


HOST_CHECKS: tuple[Check, ...] = (
    Check("time-sync", "host", "light", "time_sync", evaluate_time_sync),
    Check(
        "model-disk",
        "host",
        "light",
        "storage",
        evaluate_model_disk,
        systems=EVERY_SYSTEM,
    ),
    Check("docker-storage", "host", "light", "storage", evaluate_docker_storage),
    Check("swap", "host", "light", "swap", evaluate_swap),
    Check("nvme-health", "host", "light", "nvme", evaluate_nvme),
)
