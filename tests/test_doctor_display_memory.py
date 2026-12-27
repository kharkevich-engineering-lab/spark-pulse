"""The display-memory tip in the doctor's clean-up group (#664).

NVIDIA documents the setting as a UEFI menu and nothing else, so the doctor
prints where it is and never writes anything.
"""

from __future__ import annotations

from spark_pulse.agent import doctor
from spark_pulse.agent.doctor_checks.model import Finding, Reads


def _report(desktop_applied: bool | None) -> doctor.DoctorReport:
    report = doctor.DoctorReport(node_id="n")
    if desktop_applied is not None:
        report.add(
            Finding(
                "tuning-desktop",
                "ok",
                "",
                tuning={"id": "desktop", "present": True, "applied": desktop_applied},
            )
        )
    return report


def _gpu(*names: str) -> dict[str, Reads]:
    return {"gpu": Reads(values={"gpu_names": list(names)})}


def _tip(report: doctor.DoctorReport) -> Finding | None:
    return report.get("tuning-display-memory")


def test_a_gb10_with_no_desktop_gets_the_tip_with_the_menu_path_and_the_link():
    report = _report(True)
    doctor._display_memory_tip(report, _gpu("NVIDIA GB10"))
    tip = _tip(report)
    assert tip is not None and tip.status == "ok"
    info = tip.tuning
    assert info["id"] == "display_memory" and info["tip"] is True
    assert info["can_treat"] is False and info["applied"] is False
    lines = info["apply_commands"]
    assert any("Display Reserved Memory" in line for line in lines)
    assert any("0.5 GB" in line for line in lines)
    assert lines[-1] == doctor.DISPLAY_MEMORY_DOCS
    assert info["restore_commands"] == []


def test_it_does_not_say_how_much_is_reserved_now():
    report = _report(True)
    doctor._display_memory_tip(report, _gpu("NVIDIA GB10"))
    assert _tip(report).tuning["memory_bytes"] is None


def test_a_desktop_that_is_running_gets_no_tip():
    report = _report(False)
    doctor._display_memory_tip(report, _gpu("NVIDIA GB10"))
    assert _tip(report) is None


def test_a_node_whose_desktop_was_not_read_gets_no_tip():
    report = _report(None)
    doctor._display_memory_tip(report, _gpu("NVIDIA GB10"))
    assert _tip(report) is None


def test_another_gpu_gets_no_tip():
    report = _report(True)
    doctor._display_memory_tip(report, _gpu("NVIDIA GeForce RTX 3060"))
    assert _tip(report) is None
    doctor._display_memory_tip(report, {})
    assert _tip(report) is None
