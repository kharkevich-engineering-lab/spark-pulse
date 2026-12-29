"""The control plane upgrades itself (#643).

What is held here: it is refused wherever it cannot work and says why; every
step is in the record as it starts; nothing is installed before the way back is
on disk; a build that fails its check is replaced before any restart; and a new
version that keeps failing to start is put back with the backup.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spark_pulse.app import create_app
from spark_pulse.tools import release_check, self_update


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    """A state directory of its own, and a release that is out."""
    monkeypatch.setattr(self_update, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(self_update, "_thread", None)
    monkeypatch.setattr(self_update, "_leaving", False)
    monkeypatch.setattr(self_update, "get_version", lambda: "2.16.2")
    monkeypatch.setattr(release_check, "get_version", lambda: "2.16.2")
    monkeypatch.setattr(release_check, "_fetch_latest", lambda: "2.17.0")
    # The environment decides, whatever an earlier test left in the settings.
    monkeypatch.setenv("SPARK_PULSE_UPDATE_CHECK", "1")
    monkeypatch.setenv("SPARK_PULSE_SELF_UPDATE", "1")
    release_check.reset()
    yield
    release_check.reset()


@pytest.fixture
def real(monkeypatch, tmp_path):
    """The real steps, over a database file and a pip that writes wheels."""
    monkeypatch.setenv("SIMULATION_MODE", "0")
    database = tmp_path / "spark-pulse.db"
    conn = sqlite3.connect(database)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES ('before')")
    conn.commit()
    conn.close()
    (tmp_path / "settings.json").write_text('{"webui_port": 8100}')
    monkeypatch.setattr(self_update, "_sqlite_file", lambda: database)
    monkeypatch.setattr(self_update, "_environment_reasons", lambda service: [])
    monkeypatch.setattr(self_update, "busy", lambda: {"downloads": 0})

    calls: list[tuple[str, ...]] = []

    def pip(*args):
        calls.append(args)
        if args[0] == "download":
            version = args[-1].split("==")[1]
            wheel = (
                Path(args[args.index("-d") + 1])
                / f"spark_pulse-{version}-py3-none-any.whl"
            )
            wheel.write_bytes(f"wheel {version}".encode())

    monkeypatch.setattr(self_update, "_pip", pip)
    monkeypatch.setattr(
        self_update,
        "_published_digests",
        lambda version: {
            f"spark_pulse-{version}-py3-none-any.whl": hashlib.sha256(
                f"wheel {version}".encode()
            ).hexdigest()
        },
    )
    monkeypatch.setattr(self_update, "_check", lambda backup: None)
    return calls


def _installs(calls):
    return [Path(c[-1]).name for c in calls if c[0] == "install"]


# ── Whether it is offered ────────────────────────────────────────────────────


def test_simulation_can_upgrade_and_only_changes_the_record():
    plan = self_update.plan()
    assert plan["can_upgrade"] is True
    assert (plan["from"], plan["to"]) == ("2.16.2", "2.17.0")
    self_update.start()
    self_update._thread.join(5)
    state = self_update.read_state()
    assert state["state"] == "done"
    assert (state["from"], state["to"]) == ("2.16.2", "2.17.0")


def test_no_newer_release_is_a_reason(monkeypatch):
    monkeypatch.setattr(release_check, "_fetch_latest", lambda: "2.16.2")
    release_check.reset()
    plan = self_update.plan()
    assert plan["can_upgrade"] is False
    assert plan["reasons"] == ["no newer release is known"]
    with pytest.raises(self_update.CannotUpgrade, match="no newer release"):
        self_update.start()


def test_turned_off_is_a_reason(monkeypatch):
    monkeypatch.setenv("SPARK_PULSE_SELF_UPDATE", "0")
    assert "turned off" in self_update.plan()["reasons"][0]


def test_busy_work_needs_a_yes(monkeypatch):
    monkeypatch.setattr(
        self_update,
        "busy",
        lambda: {"downloads": 2, "benchmarks": 0, "runs_settling": 0},
    )
    with pytest.raises(self_update.Busy, match="downloads 2"):
        self_update.start()
    self_update.start(confirm_busy=True)
    self_update._thread.join(5)
    assert self_update.read_state()["state"] == "done"


def test_busy_counts_what_a_restart_ends(monkeypatch):
    from spark_pulse import tools

    monkeypatch.setattr(
        tools.models,
        "list_downloads",
        lambda: [{"status": "running"}, {"status": "completed"}, {"status": "queued"}],
    )
    monkeypatch.setattr(
        tools.benchmarking, "list_benchmarks", lambda: [{"status": "running"}]
    )

    def broken():
        raise RuntimeError("no node answered")

    monkeypatch.setattr(tools.deploy_dispatch, "list_deployments", broken)
    assert self_update.busy() == {"downloads": 2, "benchmarks": 1, "runs_settling": 0}


class _Dist:
    def __init__(self, tmp_path, *, direct_url=None, installer="pip\n"):
        self._files = {"direct_url.json": direct_url, "INSTALLER": installer}
        self._where = tmp_path

    def read_text(self, name):
        return self._files.get(name)

    def locate_file(self, _path):
        return self._where


def _environment(monkeypatch, tmp_path, **dist):
    monkeypatch.setenv("SIMULATION_MODE", "0")
    monkeypatch.setattr(
        self_update.importlib.metadata,
        "distribution",
        lambda name: _Dist(tmp_path, **dist),
    )
    monkeypatch.setattr(self_update, "_sqlite_file", lambda: tmp_path / "db")
    monkeypatch.setattr(self_update.leadership, "current", lambda: None)
    monkeypatch.setattr(self_update, "_restart_policy", lambda: "on-failure")
    monkeypatch.setattr(self_update.importlib.util, "find_spec", lambda name: object())


def test_a_pip_install_under_a_restarting_unit_has_no_reason(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path)
    assert self_update._environment_reasons(service=True) == []


def test_every_place_it_cannot_work_says_so(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path, direct_url='{"url": "file:///src"}')
    assert (
        "not an install from PyPI" in self_update._environment_reasons(service=False)[0]
    )

    _environment(monkeypatch, tmp_path, installer="uv\n")
    assert "not made with pip" in self_update._environment_reasons(service=False)[0]

    _environment(monkeypatch, tmp_path)
    monkeypatch.setattr(self_update.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(self_update.os, "access", lambda path, mode: False)
    monkeypatch.setattr(self_update, "_sqlite_file", lambda: None)

    class Lease:
        ha = True

    monkeypatch.setattr(self_update.leadership, "current", lambda: Lease())
    monkeypatch.setattr(self_update, "_restart_policy", lambda: "no")
    reasons = " | ".join(self_update._environment_reasons(service=True))
    for part in (
        "pip is not available",
        "may not write",
        "not a SQLite file",
        "several control planes",
        "Restart=no",
    ):
        assert part in reasons
    # The CLI restarts the service itself, so the unit's policy is not its reason.
    assert "Restart=" not in " ".join(self_update._environment_reasons(service=False))


def test_an_install_made_by_an_upgrade_can_be_upgraded_again(monkeypatch, tmp_path):
    """pip records an install from a wheel file as a direct one, and an upgrade
    installs from the wheel it downloaded: without this the first upgrade from
    the console would be the last (seen on a cluster after 2.16.2 to 2.18.0)."""
    wheel = (
        tmp_path
        / "backups"
        / "pre-2.18.0-x"
        / "wheels"
        / "spark_pulse-2.18.0-py3-none-any.whl"
    )
    own = json.dumps({"archive_info": {"hash": "sha256=ab"}, "url": f"file://{wheel}"})
    _environment(monkeypatch, tmp_path, direct_url=own)
    assert self_update._environment_reasons(service=True) == []

    for other in (
        json.dumps(
            {
                "archive_info": {},
                "url": "file:///home/me/Downloads/spark_pulse-2.18.0.whl",
            }
        ),
        json.dumps(
            {"dir_info": {"editable": True}, "url": f"file://{tmp_path}/backups/src"}
        ),
        json.dumps(
            {"vcs_info": {"vcs": "git"}, "url": "https://github.com/x/spark-pulse"}
        ),
        json.dumps(
            {"archive_info": {}, "url": "https://example.org/spark_pulse-2.18.0.whl"}
        ),
        "not json",
        json.dumps(["a list"]),
    ):
        _environment(monkeypatch, tmp_path, direct_url=other)
        assert (
            "not an install from PyPI"
            in self_update._environment_reasons(service=True)[0]
        )


def test_the_restart_policy_is_read_from_this_process_s_unit(monkeypatch, tmp_path):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    assert self_update._restart_policy() is None

    monkeypatch.setenv("INVOCATION_ID", "abc")
    cgroup = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/spark-pulse.service\n"
    monkeypatch.setattr(self_update.Path, "read_text", lambda self, **kw: cgroup)
    seen = []

    def run(cmd, **kwargs):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="on-failure\n", stderr="")

    monkeypatch.setattr(self_update.subprocess, "run", run)
    assert self_update._restart_policy() == "on-failure"
    assert seen == [
        [
            "systemctl",
            "--user",
            "show",
            "-p",
            "Restart",
            "--value",
            "spark-pulse.service",
        ]
    ]

    monkeypatch.setattr(
        self_update.Path, "read_text", lambda self, **kw: "0::/init.scope\n"
    )
    assert self_update._restart_policy() is None


# ── The steps ────────────────────────────────────────────────────────────────


def test_the_steps_back_up_fetch_both_wheels_install_and_restart(real, tmp_path):
    restarted = []
    self_update._begin("2.16.2", "2.17.0")
    self_update._run("2.16.2", "2.17.0", lambda: restarted.append(1))

    state = self_update.read_state()
    assert state["state"] == "restarting"
    assert restarted == [1]
    backup = Path(state["backup"])
    assert sqlite3.connect(backup / "spark-pulse.db").execute(
        "SELECT v FROM t"
    ).fetchone() == ("before",)
    assert json.loads((backup / "settings.json").read_text()) == {"webui_port": 8100}
    # The old wheel is on disk before the new one is installed.
    assert [c[0] for c in real] == ["download", "download", "install"]
    assert real[0][-1] == "spark-pulse==2.16.2"
    assert _installs(real) == ["spark_pulse-2.17.0-py3-none-any.whl"]
    assert Path(state["old_wheel"]).name == "spark_pulse-2.16.2-py3-none-any.whl"


def test_a_wheel_that_is_not_the_published_one_installs_nothing(real, monkeypatch):
    monkeypatch.setattr(self_update, "_published_digests", lambda version: {})
    restarted = []
    self_update._run("2.16.2", "2.17.0", lambda: restarted.append(1))
    state = self_update.read_state()
    assert state["state"] == "failed"
    assert "not the file PyPI published" in state["error"]
    assert _installs(real) == []
    assert restarted == []


def test_a_build_that_fails_its_check_is_replaced_before_any_restart(real, monkeypatch):
    def check(backup):
        raise RuntimeError("the new build did not pass its check: ImportError")

    monkeypatch.setattr(self_update, "_check", check)
    restarted = []
    self_update._run("2.16.2", "2.17.0", lambda: restarted.append(1))
    state = self_update.read_state()
    assert state["state"] == "failed"
    assert "ImportError" in state["error"]
    assert _installs(real) == [
        "spark_pulse-2.17.0-py3-none-any.whl",
        "spark_pulse-2.16.2-py3-none-any.whl",
    ]
    assert restarted == []


def test_an_install_cut_short_is_put_back_and_both_reasons_are_said(real, monkeypatch):
    tried = []

    def install(wheel):
        tried.append(wheel.name)
        raise RuntimeError(f"no room for {wheel.name}")

    monkeypatch.setattr(self_update, "_install", install)
    restarted = []
    self_update._run("2.16.2", "2.17.0", lambda: restarted.append(1))
    state = self_update.read_state()
    assert tried == [
        "spark_pulse-2.17.0-py3-none-any.whl",
        "spark_pulse-2.16.2-py3-none-any.whl",
    ]
    assert state["state"] == "failed" and restarted == []
    assert "no room for spark_pulse-2.17.0" in state["error"]
    assert "putting 2.16.2 back failed" in state["error"]


def test_a_python_the_distribution_manages_is_told_the_install_is_meant(
    real, monkeypatch, tmp_path
):
    monkeypatch.setattr(self_update.sysconfig, "get_path", lambda name: str(tmp_path))
    monkeypatch.setattr(self_update.sys, "prefix", "/usr")
    monkeypatch.setattr(self_update.sys, "base_prefix", "/usr")
    self_update._install(tmp_path / "a.whl")
    (tmp_path / "EXTERNALLY-MANAGED").touch()
    self_update._install(tmp_path / "b.whl")
    # A virtual environment is its own, whatever the system Python says.
    monkeypatch.setattr(self_update.sys, "prefix", str(tmp_path / "venv"))
    self_update._install(tmp_path / "c.whl")
    assert ["--break-system-packages" in call for call in real] == [False, True, False]


def test_the_commands_are_for_the_way_this_install_was_made(monkeypatch, tmp_path):
    _environment(monkeypatch, tmp_path)
    monkeypatch.setattr(self_update, "_pip_flags", lambda: ["--break-system-packages"])
    monkeypatch.setattr(self_update, "_unit", lambda: ("spark-pulse.service", True))
    monkeypatch.setattr(self_update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(self_update.sys, "executable", "/usr/bin/python3")
    assert self_update.commands() == [
        "/usr/bin/python3 -m pip install --break-system-packages --upgrade spark-pulse",
        "spark-pulse stop-service --user",
        "spark-pulse start-service --user",
    ]
    monkeypatch.setattr(self_update, "_unit", lambda: ("spark-pulse.service", False))
    _environment(monkeypatch, tmp_path, installer="uv")
    assert self_update.commands()[:2] == [
        "uv pip install --python /usr/bin/python3 --upgrade spark-pulse",
        "spark-pulse stop-service",
    ]
    (tmp_path / "uv-receipt.toml").touch()
    assert self_update.commands()[0] == "uv tool upgrade spark-pulse"


def test_the_check_runs_the_new_build_over_a_copy_of_the_backup(monkeypatch, tmp_path):
    monkeypatch.setenv("SIMULATION_MODE", "0")
    monkeypatch.setattr(
        self_update, "_sqlite_file", lambda: tmp_path / "spark-pulse.db"
    )
    (tmp_path / "spark-pulse.db").write_bytes(b"db")
    seen = {}

    def run(cmd, **kwargs):
        seen["code"] = cmd[-1]
        seen["url"] = kwargs["env"]["SPARK_PULSE_DATABASE_URL"]
        seen["sim"] = "SIMULATION_MODE" in kwargs["env"]
        seen["copy_exists"] = (tmp_path / "check-spark-pulse.db").exists()
        return subprocess.CompletedProcess(
            cmd, seen.get("rc", 0), stdout="", stderr="boom"
        )

    monkeypatch.setattr(self_update.subprocess, "run", run)
    self_update._check(tmp_path)
    assert "import spark_pulse.app" in seen["code"] and "db.migrate()" in seen["code"]
    assert seen["url"].endswith("/check-spark-pulse.db")
    assert seen["sim"] is False and seen["copy_exists"] is True
    assert not (tmp_path / "check-spark-pulse.db").exists()

    seen["rc"] = 1
    with pytest.raises(RuntimeError, match="did not pass its check: boom"):
        self_update._check(tmp_path)


def test_pip_says_what_failed(monkeypatch):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="No matching distribution"
        )

    monkeypatch.setattr(self_update.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="pip install failed: No matching"):
        self_update._pip("install", "x")


def test_pypi_publishes_a_digest_per_file(monkeypatch):
    import httpx

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"urls": [{"filename": "a.whl", "digests": {"sha256": "abc"}}]}

    seen = []
    monkeypatch.setattr(httpx, "get", lambda url, **kw: seen.append(url) or Response())
    assert self_update._published_digests("2.17.0") == {"a.whl": "abc"}
    assert seen == ["https://pypi.org/pypi/spark-pulse/2.17.0/json"]


def test_leaving_is_a_shutdown_then_a_failure_status(monkeypatch):
    killed, exits = [], []
    monkeypatch.setattr(self_update.os, "kill", lambda pid, sig: killed.append(sig))
    monkeypatch.setattr(self_update.os, "_exit", lambda code: exits.append(code))
    monkeypatch.setattr(self_update, "LEAVE_GRACE_SECONDS", 3600)

    self_update.leave_if_asked()
    assert exits == []

    timers = []
    real_timer = self_update.threading.Timer

    def timer(*args, **kwargs):
        timers.append(real_timer(*args, **kwargs))
        return timers[-1]

    monkeypatch.setattr(self_update.threading, "Timer", timer)
    self_update._leave()
    timers[0].cancel()
    assert killed == [self_update.signal.SIGTERM]
    self_update.leave_if_asked()
    assert exits == [self_update.EXIT_FOR_RESTART]


# ── After the restart ────────────────────────────────────────────────────────


def _restarting(**fields):
    self_update._write_state(
        **{
            "state": "restarting",
            "from": "2.16.2",
            "to": "2.17.0",
            "starts": 0,
            **fields,
        }
    )


def test_a_start_of_the_new_version_is_counted_and_its_end_settles_it(monkeypatch):
    monkeypatch.setattr(self_update, "get_version", lambda: "2.17.0")
    _restarting()
    self_update.on_startup()
    assert self_update.read_state()["starts"] == 1
    assert self_update.read_state()["state"] == "restarting"
    self_update.confirm_started()
    assert self_update.read_state()["state"] == "done"


def test_the_old_version_after_the_restart_is_a_failure():
    _restarting()
    self_update.on_startup()
    state = self_update.read_state()
    assert state["state"] == "failed"
    assert "still 2.16.2" in state["error"]
    self_update.confirm_started()
    assert self_update.read_state()["state"] == "failed"


def test_a_version_that_keeps_dying_is_put_back_with_the_backup(
    real, monkeypatch, tmp_path
):
    monkeypatch.setattr(self_update, "get_version", lambda: "2.17.0")
    exits = []
    monkeypatch.setattr(self_update.os, "_exit", lambda code: exits.append(code))
    backup = self_update._backup("2.17.0")
    old = backup / "wheels" / "spark_pulse-2.16.2-py3-none-any.whl"
    _restarting(backup=str(backup), old_wheel=str(old))

    # The new version changes the database and the settings, and dies each time.
    database = tmp_path / "spark-pulse.db"
    conn = sqlite3.connect(database)
    conn.execute("UPDATE t SET v = 'migrated'")
    conn.commit()
    conn.close()
    (tmp_path / "settings.json").write_text("{}")
    Path(f"{database}-wal").write_bytes(b"stale")

    for _ in range(self_update.MAX_STARTS):
        self_update.on_startup()
    assert exits == [] and _installs(real) == []

    self_update.on_startup()
    assert _installs(real) == [old.name]
    assert exits == [self_update.EXIT_FOR_RESTART]
    assert sqlite3.connect(database).execute("SELECT v FROM t").fetchone() == (
        "before",
    )
    assert json.loads((tmp_path / "settings.json").read_text()) == {"webui_port": 8100}
    assert not Path(f"{database}-wal").exists()
    state = self_update.read_state()
    assert state["state"] == "rolled_back"
    assert "did not start 3 times" in state["error"]

    # The old version starts and says what happened.
    monkeypatch.setattr(self_update, "get_version", lambda: "2.16.2")
    self_update.on_startup()
    state = self_update.read_state()
    assert state["state"] == "failed" and "put back" in state["error"]


def test_a_way_back_that_fails_stays_on_the_new_version_and_says_so(real, monkeypatch):
    monkeypatch.setattr(self_update, "get_version", lambda: "2.17.0")
    exits = []
    monkeypatch.setattr(self_update.os, "_exit", lambda code: exits.append(code))

    def pip(*args):
        raise RuntimeError("pip install failed: disk full")

    monkeypatch.setattr(self_update, "_pip", pip)
    _restarting(
        starts=self_update.MAX_STARTS, backup="/nowhere", old_wheel="/nowhere/x.whl"
    )
    self_update.on_startup()
    state = self_update.read_state()
    assert exits == []
    assert state["state"] == "failed" and "disk full" in state["error"]


def test_an_attempt_whose_process_is_gone_is_settled_and_can_be_made_again(
    monkeypatch,
):
    # This process's own pid and no thread: the service was killed and came back.
    self_update._begin("2.16.2", "2.17.0")
    self_update._write_state(state="installing")
    assert "an upgrade is under way" not in self_update.plan()["reasons"]
    self_update.on_startup()
    state = self_update.read_state()
    assert state["state"] == "failed"
    assert state["error"] == "spark-pulse stopped while it was installing"


def test_a_stop_after_the_install_went_through_is_the_new_versions_first_start(
    monkeypatch,
):
    """Killed between the install and the restart: the record says installing,
    and what starts is the new version. That is an upgrade, with its way back,
    not a failure."""
    self_update._begin("2.16.2", "2.17.0")
    self_update._write_state(state="checking", backup="/b", old_wheel="/b/old.whl")
    monkeypatch.setattr(self_update, "get_version", lambda: "2.17.0")
    self_update.on_startup()
    state = self_update.read_state()
    assert (state["state"], state["starts"]) == ("restarting", 1)
    self_update.confirm_started()
    assert self_update.read_state()["state"] == "done"

    # Stopped before the old wheel was there to go back to: nothing was
    # installed by this attempt, whatever version runs.
    self_update._begin("2.16.2", "2.17.0")
    self_update._write_state(state="downloading")
    self_update.on_startup()
    assert self_update.read_state()["state"] == "failed"


def test_the_record_is_refreshed_between_the_two_downloads(real, monkeypatch):
    """Each download is one pip call of its own length, and the record's age is
    what tells a step that is running from one that died."""
    written = []
    write = self_update._write_state

    def spy(**fields):
        written.append(
            (fields.get("state"), len([c for c in real if c[0] == "download"]))
        )
        return write(**fields)

    monkeypatch.setattr(self_update, "_write_state", spy)
    self_update._run("2.16.2", "2.17.0", lambda: None)
    assert [w for w in written if w[0] == "downloading"] == [
        ("downloading", 0),
        ("downloading", 1),
    ]


def test_an_attempt_of_the_command_line_is_left_alone_while_it_runs(monkeypatch):
    self_update._begin("2.16.2", "2.17.0")
    self_update._write_state(state="installing", pid=4242)

    def kill(pid, sig):
        assert (pid, sig) == (4242, 0)

    monkeypatch.setattr(self_update.os, "kill", kill)
    assert "an upgrade is under way" in self_update.plan()["reasons"]
    self_update.on_startup()
    assert self_update.read_state()["state"] == "installing"
    # Too long in one step: that pid is somebody else's by now.
    monkeypatch.setattr(self_update, "STEP_LIMIT_SECONDS", -1)
    assert "an upgrade is under way" not in self_update.plan()["reasons"]


def test_a_dead_command_line_is_not_an_upgrade_under_way(monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(self_update.os, "kill", gone)
    assert self_update._alive(4242) is False
    assert self_update._alive(None) is False


def test_no_attempt_means_nothing_happens_at_startup():
    self_update.on_startup()
    self_update.confirm_started()
    assert self_update.read_state() == {}


# ── The routes and the command ───────────────────────────────────────────────


def test_the_routes_plan_start_and_refuse(monkeypatch):
    with TestClient(create_app()) as client:
        plan = client.get("/api/update/upgrade").json()
        assert plan["can_upgrade"] is True and plan["to"] == "2.17.0"
        assert set(plan["busy"]) == {"downloads", "benchmarks", "runs_settling"}

        started = client.post("/api/update/upgrade", json={})
        assert started.status_code == 202
        self_update._thread.join(5)
        assert client.get("/api/update/upgrade").json()["state"]["state"] == "done"

        monkeypatch.setenv("SPARK_PULSE_SELF_UPDATE", "0")
        refused = client.post("/api/update/upgrade")
        assert refused.status_code == 409
        assert "turned off" in refused.json()["detail"]


def test_the_command_upgrades_in_this_process_and_restarts_the_service(
    real, monkeypatch
):
    from click.testing import CliRunner

    from spark_pulse import cli

    order = []
    monkeypatch.setattr(cli, "stop_server", lambda scope: order.append(("stop", scope)))
    monkeypatch.setattr(
        cli, "start_server", lambda scope: order.append(("start", scope))
    )

    result = CliRunner().invoke(cli.main, ["upgrade", "--user", "--yes"])
    assert result.exit_code == 0, result.output
    assert "2.16.2 -> 2.17.0" in result.output
    assert order == [("stop", "user"), ("start", "user")]
    assert _installs(real) == ["spark_pulse-2.17.0-py3-none-any.whl"]

    declined = CliRunner().invoke(cli.main, ["upgrade"], input="n\n")
    assert declined.exit_code != 0
    assert len(_installs(real)) == 1


def test_the_command_says_why_it_cannot_and_what_failed(real, monkeypatch):
    from click.testing import CliRunner

    from spark_pulse import cli

    def check(backup):
        raise RuntimeError("the new build did not pass its check: boom")

    monkeypatch.setattr(self_update, "_check", check)
    failed = CliRunner().invoke(cli.main, ["upgrade", "--yes"])
    assert failed.exit_code != 0 and "boom" in failed.output

    monkeypatch.setenv("SPARK_PULSE_SELF_UPDATE", "0")
    refused = CliRunner().invoke(cli.main, ["upgrade", "--yes"])
    assert refused.exit_code != 0 and "turned off" in refused.output
