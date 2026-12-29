"""Whether a newer release is out (#643): what `/api/update` answers.

The answer is one of three things and never a guess: an update, no update, or
unknown with the reason. Nothing is asked while the check is off, and an
answer is kept so a page load is not a request to PyPI.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spark_pulse.app import create_app
from spark_pulse.tools import release_check


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    release_check.reset()
    monkeypatch.setattr(release_check, "get_version", lambda: "2.16.2")
    yield
    release_check.reset()


def _pypi_says(monkeypatch, latest):
    calls = []

    def fetch():
        calls.append(1)
        if isinstance(latest, Exception):
            raise latest
        return latest

    monkeypatch.setattr(release_check, "_fetch_latest", fetch)
    return calls


def test_a_newer_release_is_an_update_with_its_notes(monkeypatch):
    _pypi_says(monkeypatch, "2.17.0")
    answer = release_check.status()
    assert answer["version"] == "2.16.2"
    assert answer["latest"] == "2.17.0"
    assert answer["update_available"] is True
    assert answer["release_url"].endswith("/releases/tag/v2.17.0")
    assert answer["checked_at"]


@pytest.mark.parametrize("latest", ["2.16.2", "2.9.0"])
def test_the_same_or_an_older_release_is_no_update(monkeypatch, latest):
    # 2.9.0 against 2.16.2: compared as numbers, not as text.
    _pypi_says(monkeypatch, latest)
    answer = release_check.status()
    assert answer["update_available"] is False
    assert answer["release_url"] is None


def test_an_answer_is_kept(monkeypatch):
    calls = _pypi_says(monkeypatch, "2.17.0")
    release_check.status()
    release_check.status()
    assert len(calls) == 1


def test_a_failed_request_is_unknown_and_says_why_and_is_kept_too(monkeypatch):
    calls = _pypi_says(monkeypatch, OSError("no route to host"))
    answer = release_check.status()
    assert answer["update_available"] is None
    assert answer["latest"] is None
    assert "no route to host" in answer["detail"]
    release_check.status()
    assert len(calls) == 1


def test_a_kept_answer_is_asked_again_when_it_is_old(monkeypatch):
    calls = _pypi_says(monkeypatch, "2.17.0")
    release_check.status()
    monkeypatch.setattr(release_check, "FRESH_SECONDS", -1)
    release_check.reset()
    release_check.status()
    release_check.status()
    assert len(calls) == 3


def test_the_check_off_asks_nobody(monkeypatch):
    calls = _pypi_says(monkeypatch, "2.17.0")
    monkeypatch.setenv("SPARK_PULSE_UPDATE_CHECK", "0")
    answer = release_check.status()
    assert calls == []
    assert answer["enabled"] is False
    assert answer["update_available"] is None
    assert "update_check" in answer["detail"]


def test_a_dev_build_is_compared_with_nothing(monkeypatch):
    _pypi_says(monkeypatch, "2.17.0")
    monkeypatch.setattr(release_check, "get_version", lambda: "2.17.0.dev20261227")
    answer = release_check.status()
    assert answer["update_available"] is None
    assert answer["latest"] == "2.17.0"
    assert "not a release" in answer["detail"]


def test_simulation_asks_nobody_and_takes_the_release_from_the_environment(monkeypatch):
    monkeypatch.setenv("SIMULATION_MODE", "1")
    assert release_check._fetch_latest() == "2.16.2"
    monkeypatch.setenv("SPARK_PULSE_SIM_LATEST_VERSION", "3.0.0")
    assert release_check._fetch_latest() == "3.0.0"


class _Response:
    def __init__(self, version):
        self._version = version

    def raise_for_status(self):
        pass

    def json(self):
        return {"info": {"version": self._version}}


def test_pypi_is_asked_for_its_newest_stable_release(monkeypatch):
    import httpx

    seen = {}

    def get(url, **kwargs):
        seen["url"] = url
        seen["timeout"] = kwargs["timeout"]
        return _Response("2.17.0")

    monkeypatch.setenv("SIMULATION_MODE", "0")
    monkeypatch.setattr(httpx, "get", get)
    assert release_check._fetch_latest() == "2.17.0"
    assert seen == {"url": release_check.PYPI_URL, "timeout": 5.0}


def test_a_release_that_is_not_a_version_is_refused(monkeypatch):
    import httpx

    monkeypatch.setenv("SIMULATION_MODE", "0")
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: _Response("3.0.0rc1"))
    with pytest.raises(ValueError, match="not a version"):
        release_check._fetch_latest()


def test_the_route_answers_the_status(monkeypatch):
    _pypi_says(monkeypatch, "2.17.0")
    with TestClient(create_app()) as client:
        body = client.get("/api/update").json()
    assert body["update_available"] is True
    assert body["latest"] == "2.17.0"


def test_the_setting_is_reported_and_editable():
    with TestClient(create_app()) as client:
        assert client.get("/api/settings").json()["update_check"] is True
        assert (
            client.put("/api/settings", json={"update_check": False}).status_code == 200
        )
        assert client.get("/api/settings").json()["update_check"] is False
        assert client.get("/api/update").json()["enabled"] is False
        # The settings outlive the test: leave them as they were found.
        client.put("/api/settings", json={"update_check": True})
