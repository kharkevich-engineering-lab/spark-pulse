"""What a run says when a Mac's sandbox refused its engine a file (#529)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spark_pulse.tools.backends.docker import lifecycle
from spark_pulse.tools.backends.native.service import MacRunService

REFUSED = "open /Users/me/x: Operation not permitted"
RANK = SimpleNamespace(node="10.9.0.7", container=SimpleNamespace(name="sp-r0"))


def _said(monkeypatch, service, log, state=None):
    monkeypatch.setattr(lifecycle, "_log_tail", lambda _service, _name: log)
    status = {"status": "exited", "state": state or {"ExitCode": 1}}
    return lifecycle._container_exit_message(service, RANK, status)


def test_a_refused_file_is_explained(monkeypatch):
    said = _said(monkeypatch, MacRunService(object()), REFUSED)
    assert "macOS refused it something" in said
    assert said.endswith(REFUSED)


@pytest.mark.parametrize(
    ("service", "log", "state"),
    [
        (object(), REFUSED, None),  # a container is not in that sandbox
        (MacRunService(object()), "no such model", None),
        # The kernel's word on how it ended is the better one.
        (MacRunService(object()), REFUSED, {"Signal": 9}),
    ],
)
def test_nothing_else_is_put_down_to_it(monkeypatch, service, log, state):
    assert "macOS refused" not in _said(monkeypatch, service, log, state)
