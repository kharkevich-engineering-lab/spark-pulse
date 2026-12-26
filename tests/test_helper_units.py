"""One list of helper units (#374): the helper's, the control plane's currency
and the status report agree, and a unit left behind is never read as current."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from spark_pulse.agent import helper_pb2, helper_registry
from spark_pulse.agent.helper_registry import UNITS
from spark_pulse.tools import helper as helper_tools
from spark_pulse.tools.agent_update import _verdict_of

PACKAGED = "a" * 64
UNITS_RS = Path(__file__).resolve().parent.parent / "helper" / "src" / "units.rs"


def rust_rows() -> list[tuple[str, str]]:
    """``(Unit name, service)`` for each row of ``UNITS`` in units.rs."""
    text = UNITS_RS.read_text()
    rows = re.findall(r"unit: Unit::(\w+),\s*service: \"([\w-]+)\"", text)
    return [(name.upper(), service) for name, service in rows]


def test_the_control_plane_and_the_helper_list_the_same_units():
    rust = rust_rows()
    assert len(rust) == len(UNITS), (
        f"helper/src/units.rs has {len(rust)} unit rows the test could read, "
        f"the registry {len(UNITS)}: did the row layout change?"
    )
    assert [name for name, _ in rust] == list(UNITS)
    assert dict(rust) == helper_registry.SERVICES
    # Every unit the proto names is in the registry, and the status report.
    assert set(UNITS) == {v.name for v in helper_pb2.Unit.DESCRIPTOR.values} - {
        "UNIT_UNSPECIFIED"
    }
    assert helper_tools.UNITS == UNITS


class Report:
    def names(self):
        return ["SERVE", "ACTIONS", "CACHES"]

    def __init__(self, digests: dict[str, str], states: dict[str, str] | None = None):
        self.digests = digests
        self.states = states or {}

    def unit(self, name: str):
        return type(
            "U",
            (),
            {
                "state": self.states.get(name, "RUNNING"),
                "binary_sha256": self.digests.get(name, PACKAGED),
                "detail": "",
            },
        )()


def test_current_only_when_every_unit_runs_the_shipped_build():
    assert _verdict_of(Report({}), PACKAGED) == "current"


@pytest.mark.parametrize("behind", UNITS)
def test_one_unit_behind_is_pending_before_an_update_and_named_after(behind):
    report = Report({behind: "old"})
    verdict = _verdict_of(report, PACKAGED)
    after = _verdict_of(report, PACKAGED, after_update=True)
    if behind == "ACTIONS":
        # The unit that installs: an update is what fixes it, either way.
        assert verdict is None and after is None
        return
    assert verdict is None  # pending: an update restarts it
    assert after is not None
    assert after.startswith(f"unavailable: the {behind.lower()} unit still runs")
    assert f"{helper_registry.SERVICES[behind]}.service" in after


@pytest.mark.parametrize("stopped", UNITS)
def test_a_stopped_unit_is_never_idle(stopped):
    # A socket-activated unit at rest still listens, so Hello starts it and it
    # reads RUNNING; STOPPED is a socket that refused or is gone (#503).
    verdict = _verdict_of(Report({}, {stopped: "STOPPED"}), PACKAGED)
    assert verdict is not None and verdict.startswith(
        f"unavailable: the {stopped.lower()} unit is STOPPED"
    )


def test_a_unit_nobody_could_ask_is_not_current():
    verdict = _verdict_of(Report({}, {"CACHES": "UNKNOWN"}), PACKAGED)
    assert verdict is not None and "caches unit is UNKNOWN" in verdict


def test_a_unit_that_answers_wrongly_is_not_current():
    verdict = _verdict_of(Report({}, {"CACHES": "INCOMPATIBLE"}), PACKAGED)
    assert verdict is not None and verdict.startswith(
        "unavailable: the caches unit is INCOMPATIBLE"
    )
