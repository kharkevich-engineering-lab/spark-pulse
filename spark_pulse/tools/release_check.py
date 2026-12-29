"""Whether a newer release of this control plane is out (#643).

The console shows the running version in its corner; this is what lets it say
that a newer one exists. PyPI is asked, because PyPI is what an upgrade
installs from: ``info.version`` there is the newest release that is not a
pre-release.

Nothing runs in the background. The answer is fetched when somebody asks and
kept for six hours, so a control plane nobody is looking at makes no request at
all, and ``update_check`` off makes none ever (a closed network). A failed
request is kept for half an hour and says why: what could not be learned is
unknown, never "up to date".

Simulation asks nobody: the newest release is ``SPARK_PULSE_SIM_LATEST_VERSION``
or, without it, the running one. Same code otherwise, so there is no twin.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from spark_pulse.agent.known_issues import version_tuple
from spark_pulse.config import config
from spark_pulse.version import get_version

logger = logging.getLogger(__name__)

PYPI_URL = "https://pypi.org/pypi/spark-pulse/json"
RELEASE_URL = (
    "https://github.com/kharkevich-engineering-lab/spark-pulse/releases/tag/v{version}"
)
FRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 30 * 60
REQUEST_TIMEOUT_SECONDS = 5.0

_lock = threading.Lock()
#: (monotonic deadline, latest or None, detail, checked_at)
_kept: tuple[float, str | None, str, str] | None = None


def _fetch_latest() -> str:
    """The newest stable release PyPI lists. Raises on anything else."""
    if os.environ.get("SIMULATION_MODE", "0") == "1":
        return os.environ.get("SPARK_PULSE_SIM_LATEST_VERSION") or get_version()
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    response = httpx.get(
        PYPI_URL, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=True
    )
    response.raise_for_status()
    latest = response.json()["info"]["version"]
    if not isinstance(latest, str) or version_tuple(latest) is None:
        raise ValueError(f"PyPI named a release that is not a version: {latest!r}")
    return latest


def _latest() -> tuple[str | None, str, str]:
    """(latest or None, why not, when it was asked), from the kept answer if fresh."""
    global _kept
    with _lock:
        if _kept is not None and time.monotonic() < _kept[0]:
            return _kept[1:]
        checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            latest, detail, keep = _fetch_latest(), "", FRESH_SECONDS
        except Exception as exc:  # noqa: BLE001 — any failure is "unknown, and why"
            logger.info("Release check failed: %s", exc)
            latest, detail, keep = (
                None,
                f"PyPI could not be asked: {exc}",
                RETRY_SECONDS,
            )
        _kept = (time.monotonic() + keep, latest, detail, checked_at)
        return _kept[1:]


def reset() -> None:
    """Forget the kept answer (a changed setting, a test)."""
    global _kept
    with _lock:
        _kept = None


def status() -> dict[str, Any]:
    """The running version, the newest one, and whether that is an update.

    ``update_available`` is ``None`` whenever it is not known: the check is
    off, PyPI could not be asked, or this build's version is not a release's
    (a dev build compares with nothing).
    """
    current = get_version()
    answer: dict[str, Any] = {
        "version": current,
        "enabled": config.update_check,
        "latest": None,
        "update_available": None,
        "release_url": None,
        "checked_at": None,
        "detail": "",
    }
    if not config.update_check:
        answer["detail"] = "the check is off (update_check)"
        return answer
    latest, detail, checked_at = _latest()
    answer.update(latest=latest, detail=detail, checked_at=checked_at)
    mine, theirs = version_tuple(current), version_tuple(latest or "")
    if theirs is None:
        return answer
    if mine is None:
        answer["detail"] = f"{current} is not a release, so it is compared with none"
        return answer
    answer["update_available"] = theirs > mine
    if theirs > mine:
        answer["release_url"] = RELEASE_URL.format(version=latest)
    return answer
