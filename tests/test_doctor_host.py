"""The doctor's host checks (#270): time sync, the model disk, the container
runtime's storage, swap and the NVMe drive, worded from the agent's typed
readings.

The agent's own parsers are tested in ``diagnose.rs``; here are the judgements
(each with an ok, a warn or broken and an unknown path), the swap delta with and
without ``ctx.previous``, and the checks end to end over both simulated
profiles with the injectors of ``mock/node_signals.py``.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from spark_pulse.agent import diagnosis
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor import diagnose
from spark_pulse.agent.doctor_checks import CheckContext, Reads, Row
from spark_pulse.agent.doctor_checks import host as host_checks
from spark_pulse.mock import node_diagnosis, node_signals, profiles
from tests.agent_bootstrap_fixtures import make_node
from tests.test_agent_doctor import install

GIB = 1024**3
HOST_IDS = ("time-sync", "model-disk", "docker-storage", "swap", "nvme-health")


def _with(reads: Reads, **values) -> Reads:
    return replace(reads, values={**reads.values, **values})


def _check(check: str, reads: Reads, ctx: CheckContext | None = None):
    return dc.evaluate_reads(
        dc.check_for(check), reads, ctx or CheckContext(), channel="agent"
    )


def test_the_checks_are_in_the_host_category_and_all_light():
    assert [c.id for c in dc.HOST_CHECKS] == list(HOST_IDS)
    for check in dc.HOST_CHECKS:
        assert (check.category, check.tier, check.privilege) == (
            "host",
            "light",
            "none",
        )
        assert check.read in diagnosis.READS


# -- time-sync ---------------------------------------------------------------


def _time(synchronized: str, ntp: str, read: bool = True, problem: str = "") -> Reads:
    return Reads(
        values={
            "read": read,
            "problem": problem,
            "synchronized": synchronized,
            "ntp": ntp,
        }
    )


def test_a_synchronised_clock_is_ok_whatever_the_switch_says():
    assert _check("time-sync", _time("yes", "yes")).status == "ok"
    other = _check("time-sync", _time("yes", "no"))
    assert other.status == "ok" and "some other time service" in other.detail


def test_an_unsynchronised_clock_with_the_service_off_is_broken_and_fixable():
    found = _check("time-sync", _time("no", "no"))
    assert found.status == "broken" and found.verdict == dc.FIXABLE
    assert found.remedy == "sudo timedatectl set-ntp true"
    assert found.remedy == dc.TIME_SYNC_REMEDY


def test_an_unsynchronised_clock_with_the_service_on_is_a_humans_and_not_fixable():
    found = _check("time-sync", _time("no", "yes"))
    assert found.status == "broken" and found.verdict == dc.NEEDS_HUMAN
    assert found.remedy != dc.TIME_SYNC_REMEDY
    assert "cannot reach its time source" in found.detail
    # With the switch unread the cause is unknown: never a fix.
    unread = _check("time-sync", _time("no", ""))
    assert unread.verdict == dc.NEEDS_HUMAN and unread.remedy != dc.TIME_SYNC_REMEDY


def _fresh(uptime=None, age=None, ntp="yes") -> Reads:
    values = dict(_time("no", ntp).values)
    if uptime is not None:
        values["uptime_seconds"] = uptime
    if age is not None:
        values["service_age_seconds"] = age
    return Reads(values=values)


def test_a_clock_just_after_boot_is_waiting_for_its_first_sync_not_broken():
    found = _check("time-sync", _fresh(uptime=90, age=85))
    assert found.status == "warn" and "waiting for the first sync" in found.detail
    assert found.verdict == dc.NOTHING_TO_DO and not found.remedy


def test_a_service_just_switched_on_on_a_long_running_node_is_waiting_too():
    found = _check("time-sync", _fresh(uptime=900_000, age=12))
    assert found.status == "warn" and "12s ago" in found.detail


def test_a_service_that_has_run_a_long_time_and_cannot_sync_is_broken():
    found = _check("time-sync", _fresh(uptime=900_000, age=800_000))
    assert found.status == "broken" and found.verdict == dc.NEEDS_HUMAN
    # With no age to go on (another time service), it is judged as before.
    assert _check("time-sync", _fresh()).status == "broken"
    # A service that is off is never "waiting".
    assert _check("time-sync", _fresh(uptime=900_000, ntp="no")).status == "broken"


def test_another_time_service_in_charge_is_named_and_gets_no_switch_remedy():
    values = dict(_time("no", "no").values)
    values["other_service"] = "chrony"
    found = _check("time-sync", Reads(values=values))
    assert found.status == "broken" and found.verdict == dc.NEEDS_HUMAN
    assert "chrony" in found.detail and found.remedy != dc.TIME_SYNC_REMEDY
    # Nor is the switch offered when the clock is on and still not synchronised.
    values["ntp"] = "yes"
    assert _check("time-sync", Reads(values=values)).verdict == dc.NEEDS_HUMAN


def test_a_freshly_booted_node_with_the_switch_off_waits_too():
    values = dict(_time("no", "no").values)
    values["uptime_seconds"] = 90
    found = _check("time-sync", Reads(values=values))
    assert found.status == "warn" and "waiting for the first sync" in found.detail


def test_a_time_sync_the_node_would_not_say_is_unknown():
    found = _check(
        "time-sync", _time("", "", read=False, problem="timedatectl is not installed")
    )
    assert found.status == "unknown" and "not installed" in found.detail
    assert _check("time-sync", Reads(reachable=False, error="gone")).status == "unknown"


# -- model-disk and docker-storage -------------------------------------------


def _fs(subject: str, free: int, *, free_inodes: int = 200_000_000, **extra) -> Row:
    return Row(
        subject=subject,
        kind="fs",
        values={
            "path": "/x",
            "exact": True,
            "free_bytes": free,
            "total_bytes": 4096 * GIB,
            "free_inodes": free_inodes,
            "total_inodes": 244_000_000,
            **extra,
        },
    )


def _storage(*rows: Row, runtime="docker", driver="overlayfs", problem="") -> Reads:
    return Reads(
        values={
            "runtime": runtime,
            "driver": driver,
            "root": "/var/lib/docker",
            "driver_read": bool(driver),
            "problem": problem,
        },
        rows=rows,
    )


def test_plenty_of_room_on_both_is_ok_and_says_how_much():
    reads = _storage(_fs("hf-cache", 900 * GIB), _fs("engine-root", 400 * GIB))
    found = _check("model-disk", reads)
    assert found.status == "ok"
    assert "900.0 GiB" in found.detail and "400.0 GiB" in found.detail


def test_a_full_cache_or_root_is_a_warning_that_deletes_nothing():
    reads = _storage(_fs("hf-cache", 2 * GIB), _fs("engine-root", 400 * GIB))
    found = _check("model-disk", reads)
    assert found.status == "warn" and found.verdict == dc.NEEDS_HUMAN
    assert "Hugging Face cache" in found.detail and "2.0 GiB free" in found.detail
    assert "does not delete" in found.remedy
    root = _check(
        "model-disk", _storage(_fs("hf-cache", 400 * GIB), _fs("engine-root", GIB))
    )
    assert root.status == "warn" and "container runtime's root" in root.detail


def test_exhausted_inodes_warn_with_bytes_to_spare_and_no_table_is_not_judged():
    few = _storage(
        _fs("hf-cache", 900 * GIB, free_inodes=500), _fs("engine-root", GIB * 400)
    )
    found = _check("model-disk", few)
    assert found.status == "warn" and "500 inodes free" in found.detail
    # btrfs and zfs report zero inodes: not reported, so not a fault.
    bare = _fs("hf-cache", 900 * GIB, free_inodes=0, total_inodes=0)
    assert (
        _check("model-disk", _storage(bare, _fs("engine-root", 400 * GIB))).status
        == "ok"
    )


def test_a_place_that_was_not_measured_is_unknown_never_ok():
    unmeasured = Row(
        subject="engine-root", kind="fs", status="unknown", reason="unmeasured"
    )
    found = _check("model-disk", _storage(_fs("hf-cache", 900 * GIB), unmeasured))
    assert found.status == "unknown" and "could not be measured" in found.detail
    # No runtime root at all (no docker, no podman) leaves it unknown too.
    none = _storage(
        _fs("hf-cache", 900 * GIB), runtime="", driver="", problem="neither installed"
    )
    gone = _check("model-disk", none)
    assert gone.status == "unknown" and "neither installed" in gone.detail
    # A warning on one place is still said when the other is unknown.
    mixed = _check("model-disk", _storage(_fs("hf-cache", GIB), unmeasured))
    assert mixed.status == "warn"


@pytest.mark.parametrize(
    "runtime, driver",
    [("docker", "overlay2"), ("docker", "overlayfs"), ("podman", "overlay")],
)
def test_the_expected_storage_driver_is_ok(runtime, driver):
    found = _check("docker-storage", _storage(runtime=runtime, driver=driver))
    assert found.status == "ok" and driver in found.detail


def test_another_driver_is_a_warning_with_the_reason_and_the_cost():
    found = _check("docker-storage", _storage(driver="vfs"))
    assert found.status == "warn" and found.verdict == dc.NEEDS_HUMAN
    assert "vfs" in found.detail and "overlay2" in found.detail
    assert "pulled again" in found.remedy
    podman = _check("docker-storage", _storage(runtime="podman", driver="vfs"))
    assert podman.status == "warn" and "overlay" in podman.remedy
    # Podman's overlay is not Docker's overlay2 and the reverse.
    assert (
        _check("docker-storage", _storage(runtime="podman", driver="overlay2")).status
        == "warn"
    )


def test_a_runtime_that_did_not_say_its_driver_is_unknown():
    down = _storage(driver="", problem="Cannot connect to the Docker daemon")
    found = _check("docker-storage", down)
    assert found.status == "unknown" and "Cannot connect" in found.detail
    none = _storage(runtime="", driver="", problem="neither docker nor podman")
    assert _check("docker-storage", none).status == "unknown"


# -- swap --------------------------------------------------------------------


def _swap(
    total_kb=0, used_kb=0, pswpin=0, pswpout=0, swaps=True, counters=True
) -> Reads:
    values: dict = {"swaps_read": swaps, "counters_read": counters}
    if swaps:
        values.update(total_kb=total_kb, used_kb=used_kb, areas=[])
    if counters:
        values.update(pswpin=pswpin, pswpout=pswpout)
    return Reads(values=values)


def test_no_swap_configured_is_ok():
    found = _check("swap", _swap())
    assert found.status == "ok" and "no swap is configured" in found.detail
    assert found.readings == {"pswpin": 0.0, "pswpout": 0.0}


def test_without_a_baseline_the_absolute_swap_used_decides():
    small = _check("swap", _swap(8 * 1024 * 1024, 2048))
    assert small.status == "ok" and "no earlier reading" in small.detail
    # Idle swapped-out pages are not a node short of memory: with no baseline
    # nothing is measured, so nothing is warned about.
    idle = _check("swap", _swap(8 * 1024 * 1024, 6 * 1024 * 1024))
    assert idle.status == "ok" and idle.verdict == dc.NOTHING_TO_DO
    assert "6144 MiB of 8192 MiB of swap in use" in idle.detail


def test_idle_swapped_pages_stay_ok_when_the_counters_do_not_move():
    reads = _swap(8 * 1024 * 1024, 6 * 1024 * 1024, pswpin=1_000, pswpout=2_000)
    found = _check(
        "swap", reads, CheckContext(previous={"pswpin": 1_000.0, "pswpout": 2_000.0})
    )
    assert found.status == "ok"


def test_a_swap_delta_against_the_previous_reading_is_active_swapping():
    reads = _swap(8 * 1024 * 1024, 300_000, pswpin=5_000, pswpout=9_000)
    before = {"pswpin": 1_000.0, "pswpout": 2_000.0}
    found = _check("swap", reads, CheckContext(previous=before))
    assert found.status == "warn" and found.verdict == dc.NEEDS_HUMAN
    assert "4000 pages in and 7000 out" in found.detail
    assert "lower a run's GPU memory fraction" in found.remedy
    # Stored for the next sweep to difference against.
    assert found.readings == {"pswpin": 5_000.0, "pswpout": 9_000.0}


def test_swapping_with_a_high_swappiness_points_at_the_clean_up_that_lowers_it():
    moved = {"pswpin": 0.0, "pswpout": 0.0}
    reads = _swap(8 * 1024 * 1024, 300_000, pswpin=0, pswpout=9_000)
    found = _check("swap", _with(reads, swappiness=60), CheckContext(previous=moved))
    assert found.verdict == dc.NEEDS_DECISION
    assert "Swappiness under Node clean-up (now 60)" in found.remedy
    # Already low: nothing left to set, only memory to give back.
    low = _check("swap", _with(reads, swappiness=10), CheckContext(previous=moved))
    assert low.verdict == dc.NEEDS_HUMAN and "Swappiness" not in low.remedy


def test_swapping_says_whether_anything_waits_for_it():
    moved = {"pswpin": 0.0, "pswpout": 0.0}
    reads = _swap(8 * 1024 * 1024, 300_000, pswpin=0, pswpout=9_000)

    def detail(**extra):
        return _check(
            "swap", _with(reads, **extra), CheckContext(previous=moved)
        ).detail

    assert "Nothing was held up by it in the last 10 s" in detail(
        stall_full_avg10="0.00"
    )
    assert "waiting on memory for 32% of the last 10 s" in detail(
        stall_full_avg10="32.10"
    )
    # A node that did not say is not told that all is well.
    assert detail().endswith("MiB of swap in use")


def test_a_few_pages_over_a_whole_sweep_are_not_swapping():
    moved = {"pswpin": 0.0, "pswpout": 0.0}
    reads = _swap(8 * 1024 * 1024, 300_000, pswpin=0, pswpout=9_000)
    ten_minutes = CheckContext(previous=moved, previous_age=600)
    slow = _check("swap", reads, ten_minutes)
    # What did move is said, not rounded down to nothing.
    assert slow.status == "ok" and "only 9000 pages swapped" in slow.detail
    assert _check("swap", reads, replace(ten_minutes, previous_age=60)).status == "warn"


def test_a_quiet_delta_is_ok_even_with_swap_in_use():
    reads = _swap(8 * 1024 * 1024, 4 * 1024 * 1024, pswpin=1_010, pswpout=2_020)
    before = {"pswpin": 1_000.0, "pswpout": 2_000.0}
    found = _check("swap", reads, CheckContext(previous=before))
    assert found.status == "ok"
    assert "only 30 pages swapped since the last reading" in found.detail


def test_a_counter_that_went_backwards_is_unknown_not_a_comparison():
    found = _check(
        "swap",
        _swap(1, 0, pswpin=3, pswpout=3),
        CheckContext(previous={"pswpin": 9_000.0, "pswpout": 9_000.0}),
    )
    assert found.status == "unknown" and "backwards" in found.detail


def test_unreadable_swap_sources_are_unknown_and_say_so():
    assert _check("swap", _swap(swaps=False)).status == "unknown"
    no_counters = _check("swap", _swap(8 * 1024 * 1024, 2048, counters=False))
    assert no_counters.status == "ok"
    assert "activity is unknown" in no_counters.detail and no_counters.readings is None


# -- nvme-health -------------------------------------------------------------


def _drive(name="nvme0", **values) -> Row:
    base = {
        "model": "Samsung SSD 990 PRO 4TB",
        "firmware_rev": "4B2QJXD7",
        "state_read": True,
        "state": "live",
        "temp_c": 41.0,
        "crit_c": 85.0,
        "alarm": 0,
    }
    return Row(subject=name, kind="controller", values={**base, **values})


def _nvme(*drives: Row, present=True, listed=True, problem="") -> Reads:
    return Reads(
        values={"present": present, "listed": listed, "problem": problem}, rows=drives
    )


def test_a_live_cool_drive_is_ok():
    found = _check("nvme-health", _nvme(_drive()))
    assert found.status == "ok" and "live at 41 C" in found.detail


def test_a_dead_drive_or_a_raised_alarm_is_broken_with_the_smart_line():
    dead = _check("nvme-health", _nvme(_drive(state="dead")))
    assert dead.status == "broken" and dead.verdict == dc.NEEDS_HUMAN
    assert "sudo nvme smart-log /dev/nvme0" in dead.remedy
    alarm = _check("nvme-health", _nvme(_drive(alarm=1)))
    assert alarm.status == "broken" and "alarm" in alarm.detail


def test_within_five_degrees_of_the_critical_limit_is_a_warning():
    hot = _check("nvme-health", _nvme(_drive(temp_c=80.0)))
    assert hot.status == "warn" and "within 5 C" in hot.detail
    edge = _check("nvme-health", _nvme(_drive(temp_c=79.9)))
    assert edge.status == "ok"


def test_a_drive_with_a_temperature_and_no_critical_limit_is_judged_on_state_and_alarm():
    values = {k: v for k, v in _drive().values.items() if k != "crit_c"}
    found = _check("nvme-health", _nvme(Row("nvme0", "controller", values)))
    assert found.status == "ok" and "no critical limit reported" in found.detail
    dead = {**values, "state": "dead"}
    assert (
        _check("nvme-health", _nvme(Row("nvme0", "controller", dead))).status
        == "broken"
    )


def test_an_entry_sysfs_would_not_say_is_unknown_never_ok():
    no_state = _check("nvme-health", _nvme(_drive(state_read=False, state="")))
    assert no_state.status == "unknown" and "state could not be read" in no_state.detail
    cold = _drive()
    values = {k: v for k, v in cold.values.items() if k not in ("temp_c", "crit_c")}
    no_hwmon = _check("nvme-health", _nvme(Row("nvme0", "controller", values)))
    assert no_hwmon.status == "unknown" and "temperature" in no_hwmon.detail
    unlisted = _check("nvme-health", _nvme(listed=False, problem="permission denied"))
    assert unlisted.status == "unknown" and "permission denied" in unlisted.detail


def test_the_worst_drive_decides_and_an_unknown_never_hides_a_fault():
    found = _check(
        "nvme-health",
        _nvme(_drive("nvme0"), _drive("nvme1", state="dead")),
    )
    assert found.status == "broken" and "/dev/nvme1" in found.remedy
    mixed = _check(
        "nvme-health",
        _nvme(_drive("nvme0"), _drive("nvme1", state_read=False, state="")),
    )
    assert mixed.status == "unknown"


def test_a_node_with_no_nvme_controller_is_not_asked_to_pass():
    assert _check("nvme-health", _nvme(present=False)) is None


# -- the simulated agent, both profiles ---------------------------------------


def test_the_simulated_read_names_exist_in_the_agents_catalogue():
    assert {"time_sync", "storage", "swap", "nvme"} <= set(diagnosis.READS)
    for name in ("time_sync", "storage", "swap", "nvme"):
        assert hasattr(node_diagnosis._Reads, name)
        assert name not in node_diagnosis.FULL_ONLY


def _host(report) -> dict:
    return {c: report.get(c) for c in HOST_IDS}


async def _diagnose(agent_server, agent_fleet, agent_bundle, node):
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    return await diagnose(agent_server, report.node_id, connector=agent_fleet)


@pytest.mark.asyncio
async def test_a_healthy_spark_is_ok_on_every_host_check(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    profiles.reset()
    node = make_node(tmp_path, profile=profiles.SPARK)
    found = _host(await _diagnose(agent_server, agent_fleet, agent_bundle, node))
    profiles.reset()
    assert {k: f.status for k, f in found.items()} == {k: "ok" for k in HOST_IDS}
    assert all(f.channel == "agent" and f.category == "host" for f in found.values())


@pytest.mark.asyncio
async def test_the_workstation_answers_the_same_reads_with_podman_and_its_own_drive(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    profiles.reset()
    node = make_node(tmp_path, profile=profiles.WORKSTATION, machine="x86_64")
    found = _host(await _diagnose(agent_server, agent_fleet, agent_bundle, node))
    profiles.reset()
    assert found["docker-storage"].status == "ok"
    assert "podman stores layers with overlay" in found["docker-storage"].detail
    assert found["model-disk"].status == "ok"
    assert found["nvme-health"].status == "ok"
    assert found["time-sync"].status == "ok"
    assert found["swap"].status in ("ok", "warn")


@pytest.mark.asyncio
async def test_the_injected_faults_each_show_on_their_own_check(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    profiles.reset()
    node = make_node(tmp_path)
    node.with_ntp_off().with_model_disk_free(GIB).with_docker_storage("vfs")
    node.with_swap(8 * 1024 * 1024, 3 * 1024 * 1024).with_nvme_failing()
    found = _host(await _diagnose(agent_server, agent_fleet, agent_bundle, node))
    profiles.reset()
    assert found["time-sync"].status == "broken"
    assert found["time-sync"].remedy == dc.TIME_SYNC_REMEDY
    assert found["model-disk"].status == "warn"
    assert found["docker-storage"].status == "warn"
    assert found["swap"].status == "ok"  # no baseline: nothing measured
    assert found["nvme-health"].status == "broken"


@pytest.mark.asyncio
async def test_a_node_whose_sources_are_missing_says_unknown_and_not_ok(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    profiles.reset()
    node = make_node(tmp_path, docker_running=False)
    node.with_nvme("nvme0", state="")
    found = _host(await _diagnose(agent_server, agent_fleet, agent_bundle, node))
    profiles.reset()
    assert found["docker-storage"].status == "unknown"
    assert found["nvme-health"].status == "unknown"


@pytest.mark.asyncio
async def test_the_control_node_and_a_peer_are_asked_the_same_way(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    # No SSH is needed: the host checks are agent reads, not logins.
    profiles.reset()
    node = make_node(tmp_path, profile=profiles.SPARK)
    report = await install(agent_server, agent_fleet, node, agent_bundle)
    found = await diagnose(agent_server, report.node_id)
    profiles.reset()
    assert all(found.get(c).channel == "agent" for c in HOST_IDS)


@pytest.mark.asyncio
async def test_the_model_disk_is_measured_where_the_deploy_binds_the_cache(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    from spark_pulse.agent import doctor

    seen = []
    real = diagnosis.DiagnoseRequest.to_pb

    def spy(self):
        seen.append(self.model_dir)
        return real(self)

    monkeypatch.setattr(diagnosis.DiagnoseRequest, "to_pb", spy)
    profiles.reset()
    node = make_node(tmp_path)
    await _diagnose(agent_server, agent_fleet, agent_bundle, node)
    profiles.reset()
    assert doctor._model_dir() and doctor._model_dir() in seen


@pytest.mark.asyncio
async def test_a_freshly_booted_node_is_waiting_not_broken(
    agent_server, agent_fleet, agent_bundle, tmp_path
):
    profiles.reset()
    node = make_node(tmp_path)
    node.with_clock_unsynced().with_uptime(60)
    found = _host(await _diagnose(agent_server, agent_fleet, agent_bundle, node))
    profiles.reset()
    assert found["time-sync"].status == "warn"
    assert "waiting for the first sync" in found["time-sync"].detail


def test_the_injectors_change_only_what_they_name():
    signals = node_signals.NodeSignals()
    assert signals.timedatectl()["NTP"] == "yes"
    signals.ntp_enabled = False
    assert signals.timedatectl()["NTP"] == "no"
    assert host_checks.EXPECTED_DRIVERS["docker"] == ("overlay2", "overlayfs")


def test_a_transient_nvme_state_is_a_warning_and_only_dead_is_broken():
    for state in ("resetting", "connecting"):
        found = _check("nvme-health", _nvme(_drive(state=state)))
        assert found.status == "warn", state
        assert "not live yet" in found.detail
    odd = _check("nvme-health", _nvme(_drive(state="something-new")))
    assert odd.status == "unknown"
    both = _check(
        "nvme-health",
        _nvme(_drive("nvme0", state="resetting"), _drive("nvme1", state="dead")),
    )
    assert both.status == "broken"


def test_swap_activity_is_judged_from_the_agents_own_two_samples_without_a_baseline():
    from spark_pulse.agent.doctor_checks.host import evaluate_swap

    base = {
        "swaps_read": True,
        "counters_read": True,
        "total_kb": 8 * 1024 * 1024,
        "used_kb": 2 * 1024 * 1024,
        "pswpin": 10,
        "pswpout": 20,
        "sample_seconds": 3,
    }
    busy = evaluate_swap(
        Reads(values={**base, "pswpin_delta": 4000, "pswpout_delta": 10}),
        CheckContext(),
    )
    assert busy.status == "warn" and "3 s this read watched" in busy.detail
    quiet = evaluate_swap(
        Reads(values={**base, "pswpin_delta": 0, "pswpout_delta": 0}), CheckContext()
    )
    assert quiet.status == "ok" and "no swapping" in quiet.detail
    # Without a sample or a baseline there is nothing to compare, and it says so.
    alone = evaluate_swap(Reads(values=base), CheckContext())
    assert alone.status == "ok" and "no earlier reading" in alone.detail
    # A stored baseline still wins when there is one.
    earlier = CheckContext(previous={"pswpin": 10.0, "pswpout": 20.0})
    assert "since the last reading" in evaluate_swap(Reads(values=base), earlier).detail


async def test_a_swapping_node_is_offered_swappiness_though_it_was_not_selected(
    agent_server, agent_fleet, agent_bundle, tmp_path, monkeypatch
):
    profiles.reset()
    node = make_node(tmp_path, profile=profiles.SPARK)
    quiet = await _diagnose(agent_server, agent_fleet, agent_bundle, node)
    assert quiet.get("tuning-swappiness") is None

    node.with_swap(8 * 1024 * 1024, 300_000).with_swap_activity(0, 900_000)
    swapped = {"swap": {"pswpin": 0.0, "pswpout": 0.0}}
    monkeypatch.setattr(
        "spark_pulse.agent.doctor._stored_baseline", lambda _: (swapped, 600.0)
    )
    found = await diagnose(agent_server, quiet.node_id, connector=agent_fleet)
    assert found.get("swap").status == "warn"
    assert found.get("tuning-swappiness").tuning["value"] == 60

    # Applied, and no longer swapping: the way back is still there.
    monkeypatch.undo()
    node.path("/proc/sys/vm/swappiness", "root").write_text("10\n")
    after = await diagnose(agent_server, quiet.node_id, connector=agent_fleet)
    profiles.reset()
    assert after.get("swap").status == "ok"
    assert after.get("tuning-swappiness").tuning["applied"] is True


def test_a_request_with_a_swap_baseline_round_trips():
    from spark_pulse.agent import diagnosis as dg

    request = dg.DiagnoseRequest(swap_baseline=True)
    assert request.to_pb().swap_baseline is True
    assert dg.DiagnoseRequest.from_pb(request.to_pb()).swap_baseline is True
    assert dg.DiagnoseRequest().to_pb().swap_baseline is False


def test_stored_readings_are_a_baseline_only_while_recent(monkeypatch):
    import time

    from spark_pulse.agent import doctor
    from spark_pulse.tools import node_health

    class Before:
        readings = {"swap": {"pswpin": 1.0, "pswpout": 2.0}}
        readings_at = time.time() - 30

    monkeypatch.setattr(node_health, "_stored", lambda node_id: Before)
    monkeypatch.setattr(node_health, "_interval", lambda: 300)
    assert doctor._stored_baseline("n")[0]["swap"]["pswpin"] == 1.0
    Before.readings_at = time.time() - 4000
    assert doctor._stored_baseline("n") == ({}, None)
    Before.readings_at = None
    assert doctor._stored_baseline("n") == ({}, None)
    assert doctor._stored_baseline("") == ({}, None)
