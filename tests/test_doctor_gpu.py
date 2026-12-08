"""The doctor's GPU-stack checks (#268): the driver, the toolkit and its CDI spec,
persistence mode and Xid errors, worded from the agent's typed readings.

The agent's own parsers are tested in ``diagnose.rs``; here are the judgements
and the merge of the two Xid sources.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from spark_pulse.agent import doctor
from spark_pulse.agent import doctor_checks as dc
from spark_pulse.agent.doctor_checks import CheckContext, Reads
from spark_pulse.agent.doctor_checks import gpu as gpu_checks
from spark_pulse.mock import node_diagnosis, node_signals, profiles

NOW = time.time()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S+0000"
    )


def _gpu(check: str, reads: Reads, ctx: CheckContext | None = None):
    return dc.evaluate_reads(
        dc.check_for(check), reads, ctx or CheckContext(), channel="agent"
    )


SPARK_READS = {
    "driver": "580.95.05",
    "gpu_names": ["NVIDIA GB10"],
    "persistence": "enabled",
    "ctk_present": True,
    "ctk_version": "1.18.0",
    "cdi_path": "/var/run/cdi/nvidia.yaml",
    "cdi_driver": "580.95.05",
}


def test_the_checks_are_in_the_gpu_category_and_xid_is_full():
    tiers = {c.id: (c.category, c.tier) for c in dc.GPU_CHECKS}
    assert tiers == {
        "gpu-driver": ("gpu", "light"),
        "gpu-toolkit": ("gpu", "light"),
        "gpu-persistence": ("gpu", "light"),
        "gpu-xid": ("gpu", "full"),
    }


def test_driver_and_toolkit_versions_are_in_the_ok_detail():
    driver = _gpu("gpu-driver", Reads(values=SPARK_READS))
    toolkit = _gpu("gpu-toolkit", Reads(values=SPARK_READS))
    assert driver.status == toolkit.status == "ok"
    assert "580.95.05" in driver.detail and "NVIDIA GB10" in driver.detail
    assert "1.18.0" in toolkit.detail and "580.95.05" in toolkit.detail


def test_a_node_with_no_driver_reading_is_unknown_not_ok():
    found = _gpu("gpu-driver", Reads(values={**SPARK_READS, "driver": ""}))
    assert found.status == "unknown"


def test_a_cdi_spec_for_another_driver_is_a_warning_naming_both():
    found = _gpu(
        "gpu-toolkit", Reads(values={**SPARK_READS, "cdi_driver": "575.51.03"})
    )
    assert found.status == "warn"
    assert "575.51.03" in found.detail and "580.95.05" in found.detail
    assert "nvidia-ctk cdi generate" in found.remedy


def test_no_nvidia_ctk_is_unknown_and_no_cdi_spec_is_said():
    gone = _gpu("gpu-toolkit", Reads(values={**SPARK_READS, "ctk_present": False}))
    assert gone.status == "unknown"
    bare = _gpu("gpu-toolkit", Reads(values={**SPARK_READS, "cdi_path": ""}))
    assert bare.status == "ok" and "no CDI spec" in bare.detail


@pytest.mark.parametrize(
    "mode, status",
    [
        ("enabled", "ok"),
        ("disabled", "warn"),
        ("not_reported", "unknown"),
        ("", "unknown"),
    ],
)
def test_persistence_is_judged_and_na_is_never_a_pass(mode, status):
    found = _gpu("gpu-persistence", Reads(values={**SPARK_READS, "persistence": mode}))
    assert found.status == status
    if mode == "disabled":
        assert "first use" in found.detail


def _xid(*events: tuple[int, float], read: bool = True, problem: str = ""):
    return Reads(
        values={
            "xid_read": read,
            "xid_problem": problem,
            "xid_events": [f"{c}|{_iso(t)}" for c, t in events],
            "xid_truncated": False,
        }
    )


def test_an_xid_79_is_broken_with_its_code_and_time():
    when = NOW - 3600
    found = _gpu("gpu-xid", _xid((79, when)))
    assert found.status == "broken"
    assert "Xid 79" in found.detail
    assert gpu_checks._when(when) in found.detail


def test_an_xid_that_is_not_critical_is_a_warning():
    found = _gpu("gpu-xid", _xid((13, NOW - 60)))
    assert found.status == "warn" and "Xid 13" in found.detail


def test_xids_are_counted_per_code_and_the_critical_one_leads():
    events = [(13, NOW - 7200), (13, NOW - 3600), (79, NOW - 60)]
    found = _gpu("gpu-xid", _xid(*events))
    assert found.status == "broken"
    assert found.detail.index("Xid 79") < found.detail.index("Xid 13")
    assert "Xid 13 x2" in found.detail


def test_a_stored_event_and_a_log_line_for_the_same_xid_appear_once():
    # The log's stamp and the stored event are the same minute, other seconds.
    when = ((NOW - 600) // 60) * 60 + 5
    ctx = CheckContext(stored_xids=((79, when + 30),))
    found = _gpu("gpu-xid", _xid((79, when)), ctx)
    assert "Xid 79 x1" in found.detail
    # The same code a minute later is another occurrence.
    again = _gpu(
        "gpu-xid", _xid((79, when)), CheckContext(stored_xids=((79, when + 90),))
    )
    assert "Xid 79 x2" in again.detail


def test_a_stored_event_alone_is_enough_when_the_log_cannot_be_read():
    ctx = CheckContext(stored_xids=((79, NOW - 30),))
    found = _gpu("gpu-xid", _xid(read=False, problem="denied"), ctx)
    assert found.status == "broken"


def test_an_unreadable_log_with_no_stored_events_is_unknown_never_ok():
    for stored in ((), None):
        found = _gpu(
            "gpu-xid",
            _xid(read=False, problem="insufficient permissions"),
            CheckContext(stored_xids=stored),
        )
        assert found.status == "unknown"
        assert "not readable" in found.detail


def test_a_quiet_readable_log_is_ok():
    found = _gpu("gpu-xid", _xid(), CheckContext(stored_xids=()))
    assert found.status == "ok" and "no Xid" in found.detail


def test_a_truncated_read_says_there_may_be_more():
    reads = _xid((13, NOW - 60))
    reads = Reads(values={**reads.values, "xid_truncated": True})
    assert "cut short" in _gpu("gpu-xid", reads).detail


def test_the_critical_set_is_what_the_module_says():
    assert 79 in gpu_checks.CRITICAL_XIDS and 13 not in gpu_checks.CRITICAL_XIDS


# -- the stored events -------------------------------------------------------


def test_stored_events_are_read_for_the_window_and_unreadable_is_not_empty(
    monkeypatch,
):
    recent = int((NOW - 60) * 1000)
    old = int((NOW - 3 * 86400) * 1000)
    events = [
        {"detail": {"xid": "79"}, "time_unix_ms": recent},
        {"detail": {"code": "13"}, "time_unix_ms": recent},
        {"detail": {"xid": "48"}, "time_unix_ms": old},
        {"detail": {}, "time_unix_ms": recent},
    ]
    monkeypatch.setattr(
        doctor.tools.node_events, "history", lambda *a, **k: {"events": events}
    )
    found = doctor._stored_xids("n1")
    assert [code for code, _ in found] == [79, 13]

    def boom(*a, **k):
        raise RuntimeError("store down")

    monkeypatch.setattr(doctor.tools.node_events, "history", boom)
    assert doctor._stored_xids("n1") is None


# -- the simulated agent's answers ------------------------------------------


@pytest.mark.parametrize(
    "profile, driver, name, ctk",
    [
        (profiles.SPARK, "580.95.05", "NVIDIA GB10", "1.18.0"),
        (profiles.WORKSTATION, "550.120", "NVIDIA GeForce RTX 3060", "1.16.1"),
    ],
)
def test_both_profiles_answer_the_same_reads(profile, driver, name, ctk):
    signals = node_signals.NodeSignals.for_profile(profile)
    assert (signals.driver_version, signals.gpu_name) == (driver, name)
    assert signals.ctk_version == ctk
    spec = node_signals.cdi_spec(signals, "/var/run/cdi/nvidia.yaml")
    assert spec is not None and f"libcuda.so.{driver}" in spec[1]


def test_the_simulated_read_names_exist_in_the_agents_catalogue():
    from spark_pulse.agent import diagnosis

    assert {"gpu", "gpu_xid"} <= set(diagnosis.READS)
    assert "gpu_xid" in node_diagnosis.FULL_ONLY
