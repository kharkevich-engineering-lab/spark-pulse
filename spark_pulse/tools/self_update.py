"""The control plane upgrades itself (#643).

``pip install --upgrade spark-pulse`` and a restart, done by the control plane
from its own console or by ``spark-pulse upgrade``, with a way back.

**Where it is offered.** Only where it can work, and :func:`plan` says why
not: a pip install from PyPI (not editable, not a local file), a
site-packages this process may write, pip itself, a SQLite database (it is
backed up as a file), one control plane (several upgrade in order, by hand,
see the upgrade guide) and, for the service, systemd as its parent, because
systemd is what starts the new version.

**The steps** (:func:`_run`), each named in the state file as it starts:

1. *backing_up* — the database through SQLite's own backup, and the settings
   and secrets files, into ``backups/pre-<version>-<time>/``.
2. *downloading* — the wheel of the new release **and of the running one**,
   each checked against the sha256 PyPI publishes. The old wheel is the way
   back, so it is fetched before anything is touched.
3. *installing* — ``pip install`` of the new wheel.
4. *checking* — a fresh Python imports the new app and migrates a copy of the
   backed-up database. A build that fails is replaced by the old wheel now,
   while the old code is still the one running.
5. *restarting* — the process ends with a failure status after its ordinary
   shutdown, and the unit's ``Restart=on-failure`` starts the new version. No
   sudo and no change to the unit.

**The way back after a restart.** Every start of the new version is counted
(:func:`on_startup`) and the first that reaches the end of startup settles it
(:func:`confirm_started`). A fourth start means it kept dying: the old wheel
and the backup go back, and the old version starts and says so.

**The record.** ``upgrade.json`` beside the database: the last attempt, its
step, its result and the reason. It is what the console reads, and what
survives the restart.

Simulation runs the same state changes with nothing installed and nobody
restarted, and keeps its files in the package's ``data/`` directory.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import sysconfig
import threading
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from spark_pulse import db, tools
from spark_pulse.config import config
from spark_pulse.tools import atomic_json, leadership, release_check
from spark_pulse.version import get_version

logger = logging.getLogger(__name__)

#: What the process ends with so that ``Restart=on-failure`` starts it again.
EXIT_FOR_RESTART = 75
#: Starts the new version gets before the old one is put back.
MAX_STARTS = 3
#: How long the ordinary shutdown may take before the process just ends. Short:
#: a console that is open holds its event streams, and uvicorn waits for them.
LEAVE_GRACE_SECONDS = 5.0
CHECK_TIMEOUT_SECONDS = 300
PIP_TIMEOUT_SECONDS = 900
#: A step still named after this long is not running: no step may take longer.
STEP_LIMIT_SECONDS = 2 * PIP_TIMEOUT_SECONDS
PYPI_VERSION_URL = "https://pypi.org/pypi/spark-pulse/{version}/json"
_KEPT_FILES = ("settings.json", "secrets.json")
#: The steps that mean an attempt is under way.
ACTIVE_STATES = frozenset(
    {"backing_up", "downloading", "installing", "checking", "rolling_back"}
)

_lock = threading.Lock()
_thread: threading.Thread | None = None
_leaving = False


class CannotUpgrade(RuntimeError):
    """The upgrade was refused; the message is the reason."""


class Busy(CannotUpgrade):
    """Work that a restart ends is under way, and the caller did not say go on."""


def _simulated() -> bool:
    return os.environ.get("SIMULATION_MODE", "0") == "1"


def _state_dir() -> Path:
    if _simulated():
        return Path(db.__file__).resolve().parent / "data"
    return Path.home() / ".config" / "spark-pulse"


def _state_path() -> Path:
    return _state_dir() / "upgrade.json"


def read_state() -> dict[str, Any]:
    """The last attempt, or ``{}`` when there never was one."""
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_state(**fields: Any) -> dict[str, Any]:
    state = {**read_state(), **fields, "updated_at": _now()}
    _state_path().parent.mkdir(parents=True, exist_ok=True)
    atomic_json.write_json_atomic(_state_path(), state)
    return state


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Whether it can be done here ──────────────────────────────────────────────


def _sqlite_file() -> Path | None:
    """The database file, or None when the database is not one."""
    url = make_url(db.database_url())
    if url.get_backend_name() != "sqlite" or not url.database:
        return None
    return None if url.database == ":memory:" else Path(url.database)


def _own_install(direct_url: str) -> bool:
    """Whether a ``direct_url.json`` is the mark of this module's own install.

    An upgrade installs the wheel it downloaded and checked against PyPI from
    its backup directory, and pip records an install from a file as a direct
    one. That is still an install from PyPI: without this the first upgrade
    from here would be the last. Anything else direct (an editable install, a
    checkout, a wheel from somewhere else) is not.
    """
    try:
        info = json.loads(direct_url)
    except ValueError:
        return False
    url = str(info.get("url") or "") if isinstance(info, dict) else ""
    if "archive_info" not in info or not url.startswith("file://"):
        return False
    wheel = Path(urllib.parse.unquote(url[len("file://") :])).resolve()
    return (_state_dir() / "backups").resolve() in wheel.parents


def _environment_reasons(*, service: bool) -> list[str]:
    """Why this install cannot upgrade itself; empty when it can."""
    if _simulated():
        return []
    reasons: list[str] = []
    dist = importlib.metadata.distribution("spark-pulse")
    direct = dist.read_text("direct_url.json")
    if direct and not _own_install(direct):
        reasons.append(
            "this is not an install from PyPI (an editable install, a local "
            "file or a checkout)"
        )
    elif (dist.read_text("INSTALLER") or "").strip() != "pip":
        reasons.append("this install was not made with pip")
    if importlib.util.find_spec("pip") is None:
        reasons.append("pip is not available to this Python")
    where = str(dist.locate_file(""))
    if not os.access(where, os.W_OK):
        reasons.append(f"this process may not write to {where}")
    if _sqlite_file() is None:
        reasons.append("the database is not a SQLite file, so it is not backed up here")
    lease = leadership.current()
    if lease is not None and getattr(lease, "ha", False):
        reasons.append(
            "several control planes share this database: upgrade them in order, by hand"
        )
    if service:
        policy = _restart_policy()
        if policy not in ("on-failure", "always"):
            reasons.append(
                "nothing would start the new version: this process is not a "
                "systemd service that restarts on failure"
                + (f" (Restart={policy})" if policy else "")
            )
    return reasons


def _pip_flags() -> list[str]:
    """What pip needs to change this install.

    A distribution that manages its own Python (PEP 668) refuses a plain
    ``pip install`` outside a virtual environment. This package is already
    there, put there by an operator who said so with this flag, so replacing
    it with its next release says so too.
    """
    if sys.prefix != sys.base_prefix:
        return []
    marker = Path(sysconfig.get_path("stdlib")) / "EXTERNALLY-MANAGED"
    return ["--break-system-packages"] if marker.exists() else []


def commands() -> list[str]:
    """The same upgrade by hand, for the way this install was made."""
    dist = importlib.metadata.distribution("spark-pulse")
    if (Path(sys.prefix) / "uv-receipt.toml").exists():
        install = "uv tool upgrade spark-pulse"
    elif (dist.read_text("INSTALLER") or "").strip() == "uv":
        install = f"uv pip install --python {sys.executable} --upgrade spark-pulse"
    else:
        flags = "".join(f"{flag} " for flag in _pip_flags())
        install = f"{sys.executable} -m pip install {flags}--upgrade spark-pulse"
    user = " --user" if _unit()[1] else ""
    return [
        install,
        f"spark-pulse stop-service{user}",
        f"spark-pulse start-service{user}",
    ]


def _unit() -> tuple[str, bool]:
    """The systemd service this process runs in, and whether it is a user
    unit; ``("", False)`` outside one."""
    if not os.environ.get("INVOCATION_ID"):
        return "", False
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8").strip()
    except OSError:
        return "", False
    unit = cgroup.rsplit("/", 1)[-1]
    return (unit, "/user@" in cgroup) if unit.endswith(".service") else ("", False)


def _alive(pid: Any) -> bool:
    """Whether the process that began an attempt is still there."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _under_way(state: dict[str, Any]) -> bool:
    """Whether an attempt is running, in this process or in the CLI's."""
    if state.get("state") not in ACTIVE_STATES:
        return False
    if state.get("pid") == os.getpid():
        return _thread is not None and _thread.is_alive()
    try:
        since = datetime.fromisoformat(str(state.get("updated_at")))
        age = (datetime.now(timezone.utc) - since).total_seconds()
    except (TypeError, ValueError):
        return False
    return age < STEP_LIMIT_SECONDS and _alive(state.get("pid"))


def _restart_policy() -> str | None:
    """``Restart=`` of the unit this process runs in; None outside systemd."""
    unit, user = _unit()
    if not unit:
        return None
    scope = ["--user"] if user else []
    try:
        result = subprocess.run(
            ["systemctl", *scope, "show", "-p", "Restart", "--value", unit],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def busy() -> dict[str, int]:
    """What a restart would end or leave half done, as counts."""

    def count(read: Callable[[], list[dict[str, Any]]], states: frozenset[str]) -> int:
        try:
            return sum(1 for item in read() if item.get("status") in states)
        except Exception as exc:  # noqa: BLE001 — a count, never a refusal
            logger.info("Could not count busy work: %s", exc)
            return 0

    return {
        "downloads": count(
            tools.models.list_downloads, frozenset({"queued", "running"})
        ),
        "benchmarks": count(
            tools.benchmarking.list_benchmarks, tools.benchmarking.ACTIVE_STATUSES
        ),
        "runs_settling": count(
            tools.deploy_dispatch.list_deployments,
            frozenset({"queued", "pulling", "starting", "stopping"}),
        ),
    }


def plan(*, service: bool = True) -> dict[str, Any]:
    """Whether an upgrade can start, to what, why not, and what is in its way."""
    release = release_check.status()
    reasons: list[str] = []
    if not config.self_update:
        reasons.append("upgrading from here is turned off (self_update)")
    if release["update_available"] is not True:
        reasons.append(release["detail"] or "no newer release is known")
    reasons += _environment_reasons(service=service)
    state = read_state()
    if _under_way(state):
        reasons.append("an upgrade is under way")
    return {
        "from": release["version"],
        "to": release["latest"],
        "can_upgrade": not reasons,
        "reasons": reasons,
        "commands": commands(),
        "busy": busy() if service else {},
        "state": state,
    }


# ── The steps ────────────────────────────────────────────────────────────────


def _pip(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pip", "--disable-pip-version-check", *args],
        capture_output=True,
        text=True,
        timeout=PIP_TIMEOUT_SECONDS,
        check=False,
    )
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()[-1500:]
        raise RuntimeError(f"pip {args[0]} failed: {tail}")


def _install(wheel: Path) -> None:
    _pip("install", "--no-input", *_pip_flags(), str(wheel))


def _published_digests(version: str) -> dict[str, str]:
    """File name → sha256, as PyPI publishes them for one release."""
    import httpx  # noqa: PLC0415 — as `readiness` imports it

    response = httpx.get(
        PYPI_VERSION_URL.format(version=version),
        timeout=release_check.REQUEST_TIMEOUT_SECONDS * 4,
        follow_redirects=True,
    )
    response.raise_for_status()
    return {
        item["filename"]: item["digests"]["sha256"] for item in response.json()["urls"]
    }


def _backup(version: str) -> Path:
    """Copy the database and the settings aside; the directory they went to."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = _state_dir() / "backups" / f"pre-{version}-{stamp}"
    target.mkdir(parents=True, mode=0o700)
    database = _sqlite_file()
    if database is not None and database.exists():
        # SQLite's own backup: consistent while the service writes, WAL included.
        source = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        copy = sqlite3.connect(target / database.name)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()
    for name in _KEPT_FILES:
        path = _state_dir() / name
        if path.exists():
            shutil.copy2(path, target / name)
    return target


def _download(version: str, wheels: Path) -> Path:
    """One release's wheel from PyPI, refused unless its sha256 is PyPI's."""
    wheels.mkdir(parents=True, exist_ok=True)
    _pip(
        "download",
        "--no-deps",
        "--no-input",
        "-d",
        str(wheels),
        f"spark-pulse=={version}",
    )
    found = sorted(wheels.glob(f"spark_pulse-{version}-*.whl"))
    if not found:
        raise RuntimeError(f"pip downloaded no wheel of spark-pulse {version}")
    wheel = found[0]
    published = _published_digests(version).get(wheel.name)
    actual = hashlib.sha256(wheel.read_bytes()).hexdigest()
    if published != actual:
        raise RuntimeError(
            f"{wheel.name} is not the file PyPI published "
            f"(sha256 {actual}, published {published})"
        )
    return wheel


def _check(backup: Path) -> None:
    """The installed build imports and migrates a copy of the database."""
    env = {k: v for k, v in os.environ.items() if k != "SIMULATION_MODE"}
    database = _sqlite_file()
    if database is not None and (backup / database.name).exists():
        copy = backup / f"check-{database.name}"
        shutil.copy2(backup / database.name, copy)
        env["SPARK_PULSE_DATABASE_URL"] = f"sqlite:///{copy}"
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import spark_pulse.app; from spark_pulse import db; db.migrate()",
            ],
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_SECONDS,
            check=False,
            env=env,
        )
    finally:
        for leftover in backup.glob("check-*"):
            leftover.unlink(missing_ok=True)
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip()[-1500:]
        raise RuntimeError(f"the new build did not pass its check: {tail}")


def _leave() -> None:
    """End the process so that the unit starts the new version.

    The ordinary shutdown first (SIGTERM: uvicorn drains, the lifespan gives
    the lease up), then :func:`leave_if_asked` at its end; a shutdown that an
    open stream holds up is cut after :data:`LEAVE_GRACE_SECONDS`.
    """
    global _leaving
    _leaving = True
    timer = threading.Timer(LEAVE_GRACE_SECONDS, os._exit, (EXIT_FOR_RESTART,))
    timer.daemon = True
    timer.start()
    os.kill(os.getpid(), signal.SIGTERM)


def leave_if_asked() -> None:
    """The lifespan's last line: a clean exit would not be restarted."""
    if _leaving:
        os._exit(EXIT_FOR_RESTART)


def _run(frm: str, to: str, restart: Callable[[], None]) -> None:
    try:
        if _simulated():
            for step in ("backing_up", "downloading", "installing", "checking"):
                _write_state(state=step)
            _write_state(state="done", finished_at=_now())
            return
        _write_state(state="backing_up")
        backup = _backup(to)
        _write_state(state="downloading", backup=str(backup))
        old = _download(frm, backup / "wheels")
        # Said again between the two: each download is one pip call, and the
        # record's age is what tells a step that runs from one that died.
        _write_state(state="downloading")
        new = _download(to, backup / "wheels")
        _write_state(state="installing", old_wheel=str(old))
        try:
            _install(new)
            _write_state(state="checking")
            _check(backup)
        except Exception as exc:
            # An install cut short leaves neither version whole, so it is put
            # back like a build that fails its check.
            _write_state(state="rolling_back")
            try:
                _install(old)
            except Exception as back:  # noqa: BLE001 — both reasons are said
                raise RuntimeError(
                    f"{exc}; and putting {frm} back failed: {back}"
                ) from exc
            raise
        _write_state(state="restarting", starts=0)
        logger.warning("Upgraded %s -> %s; restarting", frm, to)
        restart()
    except Exception as exc:  # noqa: BLE001 — every failure ends in the record
        logger.exception("Upgrade %s -> %s failed", frm, to)
        _write_state(state="failed", error=str(exc), finished_at=_now())


def _begin(frm: str, to: str) -> None:
    _write_state(
        state="backing_up",
        **{"from": frm, "to": to},
        pid=os.getpid(),
        started_at=_now(),
        finished_at=None,
        error="",
        starts=0,
        backup="",
        old_wheel="",
    )


def start(*, confirm_busy: bool = False) -> dict[str, Any]:
    """Begin an upgrade in the background; the state it began with."""
    global _thread
    with _lock:
        answer = plan()
        if not answer["can_upgrade"]:
            raise CannotUpgrade("; ".join(answer["reasons"]))
        if any(answer["busy"].values()) and not confirm_busy:
            raise Busy(
                "work that a restart ends is under way: "
                + ", ".join(f"{k} {v}" for k, v in answer["busy"].items() if v)
            )
        _begin(answer["from"], answer["to"])
        _thread = threading.Thread(
            target=_run,
            args=(answer["from"], answer["to"], _leave),
            name="self-update",
            daemon=True,
        )
        _thread.start()
    return read_state()


def run_now(restart: Callable[[], None]) -> dict[str, Any]:
    """The same upgrade in this process (``spark-pulse upgrade``)."""
    answer = plan(service=False)
    if not answer["can_upgrade"]:
        raise CannotUpgrade("; ".join(answer["reasons"]))
    _begin(answer["from"], answer["to"])
    _run(answer["from"], answer["to"], restart)
    return read_state()


# ── After the restart ────────────────────────────────────────────────────────


def _roll_back(state: dict[str, Any]) -> None:
    """Put the backup and the old wheel back. The caller ends the process.

    The files first: stopped half way, the next start is still the new
    version's and does all of it again. The other way round it would be the
    old version, on a database it may not know."""
    logger.error(
        "spark-pulse %s did not start %d times; going back to %s",
        state.get("to"),
        MAX_STARTS,
        state.get("from"),
    )
    backup = Path(state["backup"])
    database = _sqlite_file()
    if database is not None and (backup / database.name).exists():
        for suffix in ("-wal", "-shm"):
            Path(f"{database}{suffix}").unlink(missing_ok=True)
        shutil.copy2(backup / database.name, database)
    for name in _KEPT_FILES:
        if (backup / name).exists():
            shutil.copy2(backup / name, _state_dir() / name)
    _install(Path(state["old_wheel"]))


def on_startup() -> None:
    """The lifespan's first line: count this start, or go back.

    Runs before anything opens the database, so a restore is a file copy.
    """
    state = read_state()
    if state.get("state") == "rolled_back":
        _write_state(state="failed", finished_at=_now())
        return
    if state.get("state") in ACTIVE_STATES and not _under_way(state):
        # Killed in the middle: the record would say "installing" for good.
        if get_version() == state.get("to") and state.get("old_wheel"):
            # The install had gone through before the stop, so this is the new
            # version's first start whatever the record says: counted and
            # settled like any other, with the way back it was given.
            state = _write_state(state="restarting", starts=0)
        else:
            _write_state(
                state="failed",
                error=f"spark-pulse stopped while it was {state['state'].replace('_', ' ')}",
                finished_at=_now(),
            )
            return
    if state.get("state") != "restarting":
        return
    if get_version() != state.get("to"):
        _write_state(
            state="failed",
            error=f"still {get_version()} after the restart",
            finished_at=_now(),
        )
        return
    starts = int(state.get("starts") or 0) + 1
    if starts <= MAX_STARTS:
        _write_state(starts=starts)
        return
    try:
        _roll_back(state)
    except Exception as exc:  # noqa: BLE001 — say so and stay on the new build
        logger.exception("Going back to %s failed", state.get("from"))
        _write_state(
            state="failed",
            error=f"{state.get('to')} kept failing to start, and going back failed: {exc}",
            finished_at=_now(),
        )
        return
    _write_state(
        state="rolled_back",
        error=f"{state.get('to')} did not start {MAX_STARTS} times; "
        f"{state.get('from')} and the backup were put back",
    )
    os._exit(EXIT_FOR_RESTART)


def confirm_started() -> None:
    """The end of a startup: the new version is up, the attempt is settled."""
    state = read_state()
    if state.get("state") == "restarting" and get_version() == state.get("to"):
        _write_state(state="done", finished_at=_now())
        logger.warning("Upgrade %s -> %s done", state.get("from"), state.get("to"))
