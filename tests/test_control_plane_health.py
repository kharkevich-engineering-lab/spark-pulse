"""A control plane that is failing says so: the log, the loops, the agent and
the detailed health answer."""

from __future__ import annotations

import asyncio
import logging
import sys
import time

import pytest
from fastapi.testclient import TestClient

from spark_pulse import logging_setup
from spark_pulse.agent import local
from spark_pulse.app import create_app
from spark_pulse.tools import control_health, event_log, leadership
from spark_pulse.tools.events import DeploymentEvent, EventType

# ── The log ──────────────────────────────────────────────────────────────────


@pytest.fixture
def clean_root_logger():
    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    quiet = {n: logging.getLogger(n).level for n in logging_setup.QUIET_LOGGERS}
    yield root
    root.handlers[:] = before[0]
    root.setLevel(before[1])
    for name, level in quiet.items():
        logging.getLogger(name).setLevel(level)


def test_the_level_is_a_word_and_an_unknown_one_is_info():
    assert logging_setup.resolve_level("debug") == logging.DEBUG
    assert logging_setup.resolve_level("WARNING") == logging.WARNING
    assert logging_setup.resolve_level("loud") == logging.INFO
    assert logging_setup.resolve_level("") == logging.INFO


def test_the_environment_sets_the_level_and_the_default_is_info(
    clean_root_logger, monkeypatch
):
    monkeypatch.delenv(logging_setup.LEVEL_ENV, raising=False)
    assert logging_setup.configure_logging() == logging.INFO
    monkeypatch.setenv(logging_setup.LEVEL_ENV, "warning")
    assert logging_setup.configure_logging() == logging.WARNING
    assert clean_root_logger.level == logging.WARNING


def test_configuring_twice_installs_one_handler(clean_root_logger):
    logging_setup.configure_logging("info")
    logging_setup.configure_logging("info")
    ours = [
        h for h in clean_root_logger.handlers if getattr(h, "_spark_pulse_handler", 0)
    ]
    assert len(ours) == 1


def test_a_credential_flag_never_reaches_the_log(clean_root_logger, capsys):
    logging_setup.configure_logging("info")
    logging.getLogger("spark_pulse.demo").info("started: serve --api-key hunter2 -x")
    err = capsys.readouterr().err
    assert "hunter2" not in err
    assert "[REDACTED]" in err
    assert err.startswith("INFO spark_pulse.demo: ")


def test_chatty_libraries_are_held_at_warning_and_uvicorn_is_left_alone(
    clean_root_logger,
):
    uvicorn_handlers = list(logging.getLogger("uvicorn.error").handlers)
    logging_setup.configure_logging("debug")
    assert logging.getLogger("urllib3").level == logging.WARNING
    assert logging.getLogger("docker").level == logging.WARNING
    assert list(logging.getLogger("uvicorn.error").handlers) == uvicorn_handlers


def test_the_access_log_drops_reads_that_worked_and_keeps_the_rest(
    clean_root_logger,
):
    access = logging.getLogger("uvicorn.access")
    logging_setup.configure_logging("info")

    def line(method: str, status: int):
        return access.makeRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '%s - "%s %s HTTP/%s" %d',
            ("1.2.3.4:5", method, "/api/x", "1.1", status),
            None,
        )

    try:
        for method in ("GET", "HEAD", "OPTIONS"):
            assert not access.filter(line(method, 200))
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert access.filter(line(method, 200)), method
            assert access.filter(line(method, 204)), method
        assert access.filter(line("GET", 500))
        assert access.filter(line("GET", 404))
        logging_setup.configure_logging("debug")
        assert access.filter(line("GET", 200))
    finally:
        for f in list(access.filters):
            access.removeFilter(f)


def test_a_cause_warns_once_until_it_is_resolved(caplog):
    log = logging.getLogger("spark_pulse.test_once")
    key = ("test", "cause")
    logging_setup.resolved(key)
    with caplog.at_level(logging.DEBUG, logger=log.name):
        assert logging_setup.warn_once(log, key, "it failed: %s", "x") is True
        assert logging_setup.warn_once(log, key, "it failed: %s", "x") is False
        assert logging_setup.warn_once(log, key, "it failed: %s", "x") is False
        warned = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warned) == 1
        logging_setup.resolved(key)
        assert logging_setup.warn_once(log, key, "it failed again") is True
    logging_setup.resolved(key)


def test_an_event_history_that_cannot_be_written_says_so_once(monkeypatch, caplog):
    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(event_log, "session_scope", broken)
    logging_setup.resolved(("event-log", "write"))
    event = DeploymentEvent(
        event_type=EventType.DEPLOYMENT_PLANNED,
        resource="dep-1",
        resource_type="deployment",
        message="planned",
    )
    with caplog.at_level(logging.DEBUG, logger=event_log.logger.name):
        for _ in range(5):
            assert event_log.record(event) is False
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1
    assert "database is locked" in warned[0].getMessage()
    logging_setup.resolved(("event-log", "write"))


# ── The loops ────────────────────────────────────────────────────────────────


@pytest.fixture
def loop_state():
    with leadership._health_lock:
        saved = dict(leadership._health)
        leadership._health.clear()
    with leadership._loops_lock:
        saved_loops = dict(leadership._loops)
    yield
    with leadership._health_lock:
        leadership._health.clear()
        leadership._health.update(saved)
    with leadership._loops_lock:
        leadership._loops.clear()
        leadership._loops.update(saved_loops)


def _register(name: str, period: float | None) -> None:
    leadership.register_loop(name, lambda: None, lambda: None, period=period)
    leadership._loop_started(name)


def test_a_loop_that_passes_is_ok(loop_state):
    _register("demo", 10.0)
    leadership.loop_pass("demo")
    [row] = leadership.loop_health()
    assert row["status"] == "ok"
    assert row["last_pass_at"] is not None
    assert row["last_error"] == ""


def test_a_loop_several_periods_late_is_unhealthy(loop_state):
    _register("demo", 10.0)
    leadership.loop_pass("demo")
    soon = time.time() + 2 * 10.0
    assert leadership.loop_health(soon)[0]["status"] == "ok"
    late = time.time() + 3 * 10.0 + leadership.LATE_GRACE_SECONDS + 5
    assert leadership.loop_health(late)[0]["status"] == "late"


def test_a_loop_that_never_passed_is_judged_from_its_start(loop_state):
    _register("demo", 5.0)
    late = time.time() + 3 * 5.0 + leadership.LATE_GRACE_SECONDS + 5
    row = leadership.loop_health(late)[0]
    assert row["status"] == "late"
    assert row["last_pass_at"] is None


def test_a_loop_without_a_period_is_never_late(loop_state):
    _register("demo", None)
    assert leadership.loop_health(time.time() + 10**6)[0]["status"] == "ok"


def test_a_failing_pass_is_recorded_and_a_good_one_clears_it(loop_state):
    _register("demo", 10.0)
    leadership.loop_failed("demo", RuntimeError("node unreachable"))
    row = leadership.loop_health()[0]
    assert row["status"] == "failing"
    assert row["last_error"] == "RuntimeError: node unreachable"
    assert row["errors"] == 1
    time.sleep(0.01)
    leadership.loop_pass("demo")
    row = leadership.loop_health()[0]
    assert row["status"] == "ok"
    assert row["last_error"] == "RuntimeError: node unreachable"  # kept as history


def test_a_loop_that_was_stopped_is_not_reported(loop_state):
    _register("demo", 10.0)
    leadership._loop_stopped("demo")
    assert leadership.loop_health() == []


def test_the_background_loops_report_their_passes(loop_state):
    from spark_pulse.tools import host_signals

    sampler = host_signals.SignalSampler(interval=0.01)
    _register(sampler.thread_name, 0.01)
    sampler.sample_once = lambda: None  # type: ignore[method-assign]
    sampler.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            if leadership.loop_health()[0]["last_pass_at"]:
                break
            time.sleep(0.01)
    finally:
        sampler.stop()
    assert leadership.loop_health()[0]["last_pass_at"] is not None


def test_the_loop_that_raises_is_recorded_by_name(loop_state):
    from spark_pulse.tools import host_signals

    sampler = host_signals.SignalSampler(interval=0.01)
    _register(sampler.thread_name, 0.01)

    def boom():
        raise RuntimeError("no node answered")

    sampler.sample_once = boom  # type: ignore[method-assign]
    sampler.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            if leadership.loop_health()[0]["errors"]:
                break
            time.sleep(0.01)
    finally:
        sampler.stop()
    row = leadership.loop_health()[0]
    assert row["errors"] >= 1
    assert "no node answered" in row["last_error"]


# ── The detailed answer ──────────────────────────────────────────────────────


def test_health_stays_a_constant_and_the_detail_is_under_api():
    client = TestClient(create_app())
    assert client.get("/health").json()["status"] == "ok"
    body = client.get("/api/health").json()
    assert body["status"] in ("ok", "degraded")
    assert body["database"]["ok"] is True
    assert set(body) >= {"loops", "local_agent", "scheduler", "problems", "role"}


def test_a_late_loop_makes_the_answer_degraded(loop_state):
    _register("demo", 10.0)
    answer = control_health.detail(now=time.time() + 600)
    assert answer["status"] == "degraded"
    assert {"kind": "loop", "name": "demo", "why": "late"} in answer["problems"]


def test_an_unreadable_database_makes_the_answer_degraded(monkeypatch):
    from spark_pulse import db

    def broken():
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "session_scope", broken)
    answer = control_health.detail()
    assert answer["status"] == "degraded"
    assert answer["database"]["ok"] is False
    assert answer["problems"][0]["kind"] == "database"


class _Agent:
    def __init__(self, **info):
        self.info = {
            "running": True,
            "connected": True,
            "restarts": 0,
            "consecutive_exits": 0,
            "last_exit_code": None,
            "last_exit_at": None,
            "keeps_dying": False,
            **info,
        }

    def health(self):
        return self.info


def _with_agent(monkeypatch, agent):
    from spark_pulse.agent import runtime as agent_runtime

    class _Runtime:
        local = agent

    monkeypatch.setattr(agent_runtime, "current", lambda: _Runtime())


def test_an_agent_that_keeps_dying_is_a_problem(monkeypatch):
    _with_agent(monkeypatch, _Agent(keeps_dying=True, running=False))
    answer = control_health.detail()
    assert {
        "kind": "agent",
        "name": "control-node-agent",
        "why": "dying",
    } in answer["problems"]


def test_an_agent_in_its_backoff_is_not_yet_a_problem(monkeypatch):
    _with_agent(
        monkeypatch, _Agent(running=False, last_exit_at=time.time(), last_exit_code=1)
    )
    assert control_health.detail()["problems"] == []


def test_an_agent_down_for_a_while_is_a_problem(monkeypatch):
    long_ago = time.time() - 120
    _with_agent(
        monkeypatch, _Agent(running=False, last_exit_at=long_ago, last_exit_code=1)
    )
    assert any(p["kind"] == "agent" for p in control_health.detail()["problems"])


# ── The control node's agent ─────────────────────────────────────────────────

_CRASH = "import sys; print('boom --api-key hunter2'); sys.exit(3)"


async def _spawn(code: str):
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


async def _until(predicate, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen")


async def test_an_agent_that_dies_is_started_again_and_its_output_is_logged(
    monkeypatch, caplog
):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    caplog.set_level(logging.DEBUG, logger=local.logger.name)
    agent = local.LocalAgent(
        await _spawn(_CRASH), "node-1", respawn=lambda: _spawn(_CRASH)
    )
    agent.supervise()
    try:
        await _until(lambda: agent.restarts >= 3)
        assert agent.keeps_dying
        assert agent.last_exit_code == 3
        assert agent.health()["keeps_dying"] is True
    finally:
        await agent.stop()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "[control agent] boom" in text
    assert "hunter2" not in text
    assert "keeps dying" in text
    # Said at the first death and at the third, not at every one.
    loud = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert 1 <= len(loud) <= 3


async def test_a_clean_exit_is_an_update_and_starts_the_next_without_alarm(
    monkeypatch, caplog
):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    caplog.set_level(logging.INFO, logger=local.logger.name)
    agent = local.LocalAgent(
        await _spawn("pass"),
        "node-1",
        respawn=lambda: _spawn("import time; time.sleep(30)"),
    )
    agent.supervise()
    # The clean-exit pause is one second: wait it out.
    try:
        await _until(lambda: agent.restarts >= 1, timeout=10)
        assert not agent.keeps_dying
        assert agent.consecutive_exits == 0
    finally:
        await agent.stop()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_an_agent_another_process_replaced_is_left_alone(monkeypatch):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    monkeypatch.setattr(local, "REPLACED_POLL_SECONDS", 0.02)
    starts = []

    async def respawn():
        starts.append(1)
        return await _spawn("import time; time.sleep(30)")

    holder = {"connected": True}
    agent = local.LocalAgent(
        await _spawn("import sys; sys.exit(1)"),
        "node-1",
        respawn=respawn,
        connected=lambda: holder["connected"],
    )
    agent.supervise()
    try:
        await asyncio.sleep(0.3)
        assert starts == []  # someone else holds the stream: do not fight it
        holder["connected"] = False
        await _until(lambda: starts)
    finally:
        await agent.stop()


async def test_stopping_the_agent_does_not_restart_it(monkeypatch):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    starts = []

    async def respawn():
        starts.append(1)
        return await _spawn("import time; time.sleep(30)")

    agent = local.LocalAgent(
        await _spawn("import time; time.sleep(30)"), "node-1", respawn=respawn
    )
    agent.supervise()
    await agent.stop()
    await asyncio.sleep(0.1)
    assert starts == []
    assert agent.process.returncode is not None


async def test_a_start_that_fails_is_tried_again_on_the_backoff(monkeypatch, caplog):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    caplog.set_level(logging.DEBUG, logger=local.logger.name)
    tries = []

    async def respawn():
        tries.append(1)
        raise FileNotFoundError("no such binary")

    agent = local.LocalAgent(
        await _spawn("import sys; sys.exit(1)"), "node-1", respawn=respawn
    )
    agent.supervise()
    try:
        await _until(lambda: len(tries) >= 3)
    finally:
        await agent.stop()
    assert "no such binary" in caplog.text


async def test_a_failed_start_counts_once_toward_keeps_dying(monkeypatch):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    tries = []
    hold = asyncio.Event()

    async def respawn():
        tries.append(1)
        if len(tries) >= 2:
            await hold.wait()  # freeze the state after one failed start
        raise FileNotFoundError("no such binary")

    agent = local.LocalAgent(
        await _spawn("import sys; sys.exit(1)"), "node-1", respawn=respawn
    )
    agent.supervise()
    try:
        await _until(lambda: len(tries) >= 2)
        # One death, then one failed start: two, not three.
        assert agent.consecutive_exits == 2
        assert not agent.keeps_dying
    finally:
        hold.set()
        await agent.stop()


async def test_a_clean_exit_right_after_a_start_is_a_death_not_a_hand_over(
    monkeypatch,
):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    monkeypatch.setattr(local, "HANDOVER_PAUSE_SECONDS", 0.01)

    async def respawn():
        return await _spawn("pass")

    agent = local.LocalAgent(await _spawn("pass"), "node-1", respawn=respawn)
    agent.supervise()
    try:
        await _until(lambda: agent.keeps_dying)
        assert agent.last_exit_code == 0
        assert agent.health()["keeps_dying"] is True
    finally:
        await agent.stop()


async def test_the_output_is_bounded_per_minute_and_never_blocks_the_agent(
    monkeypatch, caplog
):
    monkeypatch.setattr(local, "LOG_LINES_PER_MINUTE", 5)
    caplog.set_level(logging.INFO, logger=local.logger.name)
    flood = "for i in range(20000): print('line', i, 'x' * 50)"
    agent = local.LocalAgent(await _spawn(flood), "node-1")
    try:
        # 20000 lines is far more than a pipe holds: it can only finish if the
        # reader keeps up.
        await asyncio.wait_for(agent.process.wait(), timeout=30)
        await asyncio.wait_for(agent._pump_task, timeout=10)
    finally:
        await agent.stop()
    logged = [r for r in caplog.records if r.getMessage().startswith("[control agent]")]
    assert len(logged) == 5


async def test_a_line_longer_than_the_cap_is_cut(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=local.logger.name)
    agent = local.LocalAgent(await _spawn("print('y' * 5000)"), "node-1")
    try:
        await asyncio.wait_for(agent._pump_task, timeout=10)
    finally:
        await agent.stop()
    [record] = [r for r in caplog.records if "[control agent]" in r.getMessage()]
    assert len(record.getMessage()) <= local.LOG_LINE_MAX + len(local.LOG_PREFIX) + 1
