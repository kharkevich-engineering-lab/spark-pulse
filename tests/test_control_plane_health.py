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
    # An app an earlier test started left our handler here, bound to that test's
    # stderr: without it, configure_logging installs one on this test's.
    root.handlers[:] = [
        h for h in root.handlers if not getattr(h, logging_setup._HANDLER_MARK, False)
    ]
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
    late = time.time() + 3 * 10.0 + leadership.DEFAULT_STEP_LIMIT_SECONDS + 5
    assert leadership.loop_health(late)[0]["status"] == "late"


def test_a_loop_that_never_passed_is_judged_from_its_start(loop_state):
    _register("demo", 5.0)
    late = time.time() + 3 * 5.0 + leadership.DEFAULT_STEP_LIMIT_SECONDS + 5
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


def test_a_period_is_read_when_the_loop_is_judged(loop_state):
    period = [10.0]
    leadership.register_loop(
        "demo", lambda: None, lambda: None, period=lambda: period[0]
    )
    leadership._loop_started("demo")
    later = time.time() + 100
    assert leadership.loop_health(later)[0]["status"] == "late"
    period[0] = 600.0  # an operator changed the interval
    assert leadership.loop_health(later)[0]["status"] == "ok"
    assert leadership.loop_health(later)[0]["period_seconds"] == 600.0


def test_a_slow_but_healthy_two_rank_stop_is_not_late(loop_state, monkeypatch):
    """A sweep (5 s period) whose stop takes 48 s a rank, one rank after the
    other, never goes quiet for longer than a step, so it is never late."""
    import types

    from spark_pulse.tools import reconciler as rc

    clock = [1_000_000.0]
    monkeypatch.setattr(
        leadership, "time", types.SimpleNamespace(time=lambda: clock[0])
    )
    leadership.register_loop(
        "reconciler", lambda: None, lambda: None, period=5.0, step_limit=180.0
    )
    leadership._loop_started("reconciler")
    seen = []

    def converge(self, record, state):
        clock[0] += 2 * 48  # two ranks, one after the other
        seen.append(leadership.loop_health(clock[0])[0]["status"])
        return None

    monkeypatch.setattr(rc.Reconciler, "_converge", converge)
    monkeypatch.setattr(rc, "sync_state", lambda record: "pending")
    monkeypatch.setattr(
        rc.tools.deployment_records, "load", lambda: [{"id": "a"}, {"id": "b"}]
    )
    rc.Reconciler(interval=5.0).sweep()
    assert seen == ["ok", "ok"]  # 96 s into the pass, far past 3 x 5 s
    leadership.loop_pass("reconciler")
    # Stuck: nothing for longer than the longest step plus its periods.
    assert leadership.loop_health(clock[0] + 3 * 5 + 180 + 1)[0]["status"] == "late"
    assert leadership.loop_health(clock[0] + 3 * 5 + 179)[0]["status"] == "ok"


def test_a_failure_warns_again_after_a_good_pass(loop_state, caplog):
    from spark_pulse.tools import host_signals

    calls = []

    sampler = host_signals.SignalSampler(interval=0.01)

    def sample():
        calls.append(1)
        if len(calls) in (1, 2, 4):
            raise RuntimeError("node unreachable")

    sampler.sample_once = sample  # type: ignore[method-assign]
    logging_setup.resolved(("sweep", sampler.thread_name))
    with caplog.at_level(logging.DEBUG, logger=host_signals.logger.name):
        sampler.start()
        try:
            deadline = time.time() + 5
            while len(calls) < 5 and time.time() < deadline:
                time.sleep(0.01)
        finally:
            sampler.stop()
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    # Fails twice (one warning), passes, fails again (a second warning).
    assert len(warned) == 2
    logging_setup.resolved(("sweep", sampler.thread_name))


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


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch):
    monkeypatch.setattr(control_health, "_probe_done", None)
    monkeypatch.setattr(control_health, "_probe_last", None)


def test_a_hung_database_is_bounded_and_probed_once_at_a_time(monkeypatch):
    import threading

    from spark_pulse import db

    release = threading.Event()
    calls = []

    class _Hung:
        def __enter__(self):
            calls.append(1)
            release.wait(10)
            raise RuntimeError("released")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db, "session_scope", lambda: _Hung())
    monkeypatch.setattr(control_health, "DATABASE_TIMEOUT_SECONDS", 0.1)
    began = time.monotonic()
    first = control_health.detail()["database"]
    assert time.monotonic() - began < 2
    assert first["ok"] is False and "no answer" in first["error"]
    again = control_health.detail()["database"]  # one probe is still running
    assert again["ok"] is False and "age_seconds" in again
    assert len(calls) == 1
    release.set()


def test_an_unreadable_database_makes_the_answer_degraded(monkeypatch):
    from spark_pulse import db

    def broken():
        raise RuntimeError("disk full postgresql://app:hunter2@db/x\nsecond line")

    monkeypatch.setattr(db, "session_scope", broken)
    answer = control_health.detail()
    assert "hunter2" not in str(answer)
    assert "second line" not in str(answer)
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


async def test_a_running_agent_that_never_connects_is_unreachable(monkeypatch):
    monkeypatch.setattr(local, "CONNECT_GRACE_SECONDS", 0.2)
    state = {"up": False}
    agent = local.LocalAgent(
        await _spawn("import time; time.sleep(30)"),
        "node-1",
        respawn=lambda: _spawn("pass"),
        connected=lambda: state["up"],
    )
    try:
        assert agent.unreachable is False  # a start has its grace
        await asyncio.sleep(0.3)
        assert agent.unreachable is True
        assert agent.health()["unreachable"] is True
        state["up"] = True
        assert agent.unreachable is False
    finally:
        await agent.stop()


def test_an_unreachable_agent_is_a_problem(monkeypatch):
    _with_agent(monkeypatch, _Agent(unreachable=True, connected=False))
    assert {
        "kind": "agent",
        "name": "control-node-agent",
        "why": "unreachable",
    } in control_health.detail()["problems"]


async def test_keeps_dying_clears_once_it_has_run_healthy_and_connected(monkeypatch):
    monkeypatch.setattr(local, "HEALTHY_AFTER_SECONDS", 0.1)
    monkeypatch.setattr(local, "OBSERVE_SECONDS", 0.02)
    state = {"up": False}
    agent = local.LocalAgent(
        await _spawn("import time; time.sleep(30)"),
        "node-1",
        respawn=lambda: _spawn("pass"),
        connected=lambda: state["up"],
    )
    agent.consecutive_exits = 5
    agent.supervise()
    try:
        assert agent.keeps_dying
        await asyncio.sleep(0.25)
        assert agent.keeps_dying  # up long enough, but not on the stream
        state["up"] = True
        assert not agent.keeps_dying
        await _until(lambda: agent.consecutive_exits == 0)
        assert agent.health()["keeps_dying"] is False
    finally:
        await agent.stop()


# ── What reaches the log and the health answer ───────────────────────────────

SECRETS = [
    "postgresql://app:s3cr3tpw@db.example:5432/spark",
    "https://host/path?token=abc123secret&x=1",
    "https://host/path?x=1&api_key=abc123secret",
    "Authorization: Bearer abcdef0123456789xyz",
    "bearer abcdef0123456789xyz",
    "HF_TOKEN=hf_abcdefghijklmnop1234",
    "token hf_abcdefghijklmnop1234 in text",
    "password: hunter2value",
    '{"password": "hunter2value"}',
    "client_secret=hunter2value",
    "key sk-abcdefghijklmnopqrstuvwx",
    "ghp_abcdefghijklmnopqrstuv",
    "[SQL: INSERT INTO t (a) VALUES (?)]\n[parameters: ('hunter2value', 7)]",
    "--api-key hunter2value",
    "redis://:pw123word@host/0",
    "postgresql://u:p@ssword9@host/db",
    "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456",
]
LEAKS = (
    "s3cr3tpw",
    "abc123secret",
    "abcdef0123456789xyz",
    "hf_abcdefghijklmnop1234",
    "hunter2value",
    "sk-abcdefghijklmnopqrstuvwx",
    "ghp_abcdefghijklmnopqrstuv",
    "eyJhbGciOiJIUzI1NiJ9",
    "pw123word",
    "ssword9",
)


@pytest.mark.parametrize("text", SECRETS)
def test_every_shape_of_credential_is_redacted(text):
    from spark_pulse.tools.redaction import redact_text

    out = redact_text(text)
    assert not [leak for leak in LEAKS if leak in out], out
    assert "[REDACTED]" in out


def test_redaction_leaves_ordinary_text_alone():
    from spark_pulse.tools.redaction import redact_text

    for text in (
        "the reconciler swept 3 runs in 0.4 s",
        "token budget is 4096 tokens",
        "connect to postgresql://db.example:5432/spark failed",
        "GET /api/nodes 200",
    ):
        assert redact_text(text) == text


def test_a_traceback_is_redacted_in_the_log(clean_root_logger, capsys):
    logging_setup.configure_logging("info")
    log = logging.getLogger("spark_pulse.demo")
    try:
        raise RuntimeError(
            "could not connect postgresql://app:s3cr3tpw@db/x\n"
            "[parameters: ('hunter2value',)]"
        )
    except RuntimeError:
        log.exception("a pass failed with token=abc123secret")
    err = capsys.readouterr().err
    assert "Traceback" in err
    assert not [leak for leak in LEAKS if leak in err], err


def test_a_loop_error_in_the_health_answer_is_a_type_and_one_redacted_line(loop_state):
    _register("demo", 10.0)
    leadership.loop_failed(
        "demo",
        RuntimeError(
            "connect postgresql://app:s3cr3tpw@db/x failed\nsecond hunter2value"
        ),
    )
    error = leadership.loop_health()[0]["last_error"]
    assert error.startswith("RuntimeError: connect postgresql://app:[REDACTED]@db/x")
    assert "s3cr3tpw" not in error and "second" not in error


def test_the_database_error_does_not_carry_the_bound_values():
    from spark_pulse import db

    engine = db._create_engine("sqlite://")
    with pytest.raises(Exception) as caught:
        with engine.begin() as conn:
            from sqlalchemy import text

            conn.execute(
                text("INSERT INTO nope (a) VALUES (:a)"), {"a": "hunter2value"}
            )
    assert "hunter2value" not in str(caught.value)
    engine.dispose()


def test_the_url_password_is_everything_up_to_the_last_at():
    from spark_pulse.tools.redaction import redact_text

    assert redact_text("redis://:pw123@host/0") == "redis://:[REDACTED]@host/0"
    assert (
        redact_text("postgresql://u:p@ss@host/db")
        == "postgresql://u:[REDACTED]@host/db"
    )
    # A name with no password, and an @ after the path, are not credentials.
    assert redact_text("ssh://git@host/repo") == "ssh://git@host/repo"
    assert redact_text("https://host/a?mail=x@y.z") == "https://host/a?mail=x@y.z"


def test_token_is_a_word_of_its_own_not_a_prefix():
    from spark_pulse.tools.redaction import redact_text

    for kept in (
        "max_tokens=4096",
        "prompt_tokens: 812",
        "tokenizer: /models/x",
        "completion_tokens=12 tokens=3",
        "tokenizer=/m/x",
        "secrets: 3",
    ):
        assert redact_text(kept) == kept, kept
    for hidden in (
        "token=abc123",
        "hf_token: abc123",
        "HF_TOKEN=abc123",
        "access-token=abc123",
        "x.token = abc123",
        "'token': 'abc123'",
    ):
        out = redact_text(hidden)
        assert "abc123" not in out and "[REDACTED]" in out, out


@pytest.mark.parametrize(
    "unit",
    ["a", "a.", "x-", "://", "token", "token=", "--key-", "eyJ-", "bearer ", "@", ":"],
)
def test_redaction_is_linear_on_hostile_input(unit):
    from spark_pulse.tools.redaction import redact_flags, redact_text

    text = unit * (65536 // len(unit))
    for fn in (redact_text, redact_flags):
        began = time.perf_counter()
        fn(text)
        took = time.perf_counter() - began
        assert took < 0.05, (unit, fn.__name__, took)


def test_a_long_line_is_cut_before_redaction_and_never_mid_secret():
    from spark_pulse.tools.redaction import MAX_LINE_CHARS, redact_text

    line = "x " * 990 + "hf_abcdefghijklmnopqrstuvwxyz0123456789 tail"
    out = redact_text(line * 3)
    assert "hf_abcdefghijkl" not in out
    assert "more characters" in out
    one = "a" * 5000
    assert len(redact_text(one)) < MAX_LINE_CHARS
    # The cut lands inside a token shape: the half left is dropped with its word.
    edge = "y" * (MAX_LINE_CHARS - 20) + " hf_abcdefghijklmnopqrstuvwx"
    assert "hf_" not in redact_text(edge)


def test_flag_redaction_keeps_its_old_behaviour():
    from spark_pulse.tools.redaction import redact_flag_args, redact_flags

    assert redact_flags("serve --api-key X --kv-cache-dtype fp8") == (
        "serve --api-key [REDACTED] --kv-cache-dtype fp8"
    )
    assert redact_flags("--hf-token=abc --keep-alive 5") == (
        "--hf-token=[REDACTED] --keep-alive 5"
    )
    assert redact_flags("--api-key-file /x") == "--api-key-file /x"
    assert redact_flag_args(["--auth-token", "v", "--port", "1"]) == [
        "--auth-token",
        "[REDACTED]",
        "--port",
        "1",
    ]


def test_judging_a_loop_reads_its_period_outside_the_lock(loop_state):
    seen = []

    def period():
        # If the lock were held, taking it here would deadlock (not reentrant).
        got = leadership._health_lock.acquire(timeout=1)
        seen.append(got)
        if got:
            leadership._health_lock.release()
        return 10.0

    leadership.register_loop("demo", lambda: None, lambda: None, period=period)
    leadership._loop_started("demo")
    leadership.loop_health()
    assert seen == [True]


def test_a_quoted_value_is_redacted_to_its_closing_quote():
    from spark_pulse.tools.redaction import redact_text

    assert redact_text('password="my secret pw" next=1') == (
        'password="[REDACTED]" next=1'
    )
    assert redact_text("password='my secret pw' next=1") == (
        "password='[REDACTED]' next=1"
    )
    assert redact_text("{'password': 'a b c', 'user': 'bob'}") == (
        "{'password': '[REDACTED]', 'user': 'bob'}"
    )
    # An escaped quote does not end it.
    out = redact_text('password="a \\"b\\" c" rest')
    assert out == 'password="[REDACTED]" rest'
    # JSON with keys after it: the later keys stay readable, and a later
    # credential is redacted on its own.
    out = redact_text(
        '{"password": "x y z", "host": "db", "n": 3, "api_key": "k k", "ok": true}'
    )
    assert out == (
        '{"password": "[REDACTED]", "host": "db", "n": 3, '
        '"api_key": "[REDACTED]", "ok": true}'
    )
    # Never closed: to the end of the line, and the next line is untouched.
    assert redact_text('password="never closed here\nnext line') == (
        'password="[REDACTED]\nnext line'
    )


@pytest.mark.parametrize(
    "text",
    [
        'password="' * 8000,
        "password='" * 8000,
        'token="a\\' * 8000,
        "secret=" + '"' * 65536,
    ],
)
def test_unclosed_quotes_stay_linear(text):
    from spark_pulse.tools.redaction import redact_text

    began = time.perf_counter()
    redact_text(text)
    assert time.perf_counter() - began < 0.05


# ── What reads the agent's output, and the watcher's stops ───────────────────


class _Lines:
    """A stream that answers ``readline`` from a script: bytes, an exception to
    raise, or a number of seconds to wait first. ``read`` drains what is left."""

    def __init__(self, script, drain=None):
        self.script = list(script)
        self.drain = list(drain or [])
        self.drained = 0

    async def readline(self):
        while self.script:
            step = self.script.pop(0)
            if isinstance(step, float):
                await asyncio.sleep(step)
                continue
            if isinstance(step, BaseException):
                raise step
            return step
        return b""

    async def read(self, _n):
        self.drained += 1
        if self.drain:
            step = self.drain.pop(0)
            if isinstance(step, BaseException):
                raise step
            return step
        return b""


def _logged(caplog):
    return [
        r.getMessage() for r in caplog.records if local.LOG_PREFIX in r.getMessage()
    ]


async def test_a_line_over_the_readers_limit_is_skipped_and_the_rest_still_logged(
    caplog,
):
    caplog.set_level(logging.INFO, logger=local.logger.name)
    stream = asyncio.StreamReader(limit=64)
    stream.feed_data(b"x" * 500 + b"\nafter the long line\n")
    stream.feed_eof()
    await asyncio.wait_for(local._pump(stream), timeout=5)
    assert _logged(caplog) == [f"{local.LOG_PREFIX} after the long line"]


async def test_lines_left_out_are_counted_and_said_when_the_minute_ends(
    monkeypatch, caplog
):
    monkeypatch.setattr(local, "LOG_LINES_PER_MINUTE", 1)
    monkeypatch.setattr(local, "LOG_WINDOW_SECONDS", 0.05)
    caplog.set_level(logging.INFO, logger=local.logger.name)
    stream = _Lines([b"one\n", b"two\n", b"\n", b"three\n", 0.1, b"four\n"])
    await asyncio.wait_for(local._pump(stream), timeout=5)
    said = _logged(caplog)
    # The first line, then (a blank line is nothing) two left out and counted,
    # then the new minute starts with its own first line.
    assert said[0].endswith("one")
    assert any("2 more lines were not logged in the last minute" in m for m in said)
    assert said[-1].endswith("four")
    assert not any(m.endswith("two") or m.endswith("three") for m in said)


async def test_a_reader_that_breaks_says_so_and_still_empties_the_pipe(caplog):
    caplog.set_level(logging.INFO, logger=local.logger.name)
    stream = _Lines([OSError("pipe")], drain=[b"a" * 10, b"b" * 10])
    await asyncio.wait_for(local._pump(stream), timeout=5)
    assert any("its output can no longer be logged" in m for m in _logged(caplog))
    assert stream.drained == 3  # two chunks, then the end
    # Draining that fails too ends quietly: the agent never learns of it.
    broken = _Lines([OSError("pipe")], drain=[OSError("gone")])
    await asyncio.wait_for(local._pump(broken), timeout=5)
    assert broken.drained == 1


async def test_a_stop_seen_after_the_process_ended_starts_nothing(monkeypatch):
    started = []

    async def respawn():
        started.append(1)
        return await _spawn("pass")

    agent = local.LocalAgent(
        await _spawn("import time; time.sleep(30)"), "node-1", respawn=respawn
    )
    assert agent.node_id == "node-1"
    agent.supervise()
    try:
        await asyncio.sleep(0.05)
        # The flag is set, then the process ends: the watcher sees a stop, not a death.
        agent._stopping = True
        agent.process.terminate()
        await asyncio.wait_for(agent._watch_task, timeout=10)
        assert started == [] and agent.last_exit_code is None
    finally:
        await agent.stop()


async def test_a_stop_during_the_wait_for_another_agent_starts_nothing(monkeypatch):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (0.01,))
    monkeypatch.setattr(local, "REPLACED_POLL_SECONDS", 0.01)
    started = []

    async def respawn():
        started.append(1)
        return await _spawn("pass")

    agent = local.LocalAgent(
        await _spawn("pass"), "node-1", respawn=respawn, connected=lambda: True
    )
    agent.supervise()
    try:
        await _until(lambda: agent.last_exit_code == 0)
        await asyncio.sleep(0.05)  # in the wait: another agent holds the stream
        agent._stopping = True
        await asyncio.wait_for(agent._watch_task, timeout=10)
        assert started == []
    finally:
        await agent.stop()


async def test_stop_during_the_backoff_ends_the_watcher_at_once(monkeypatch):
    monkeypatch.setattr(local, "RESTART_BACKOFF", (3600.0,))
    monkeypatch.setattr(local, "HANDOVER_PAUSE_SECONDS", 3600.0)
    agent = local.LocalAgent(
        await _spawn(_CRASH), "node-1", respawn=lambda: _spawn("pass")
    )
    agent.supervise()
    await _until(lambda: agent.consecutive_exits == 1)
    await asyncio.wait_for(agent.stop(), timeout=10)
    await asyncio.wait_for(asyncio.gather(agent._watch_task, return_exceptions=True), 5)
    assert agent._watch_task.done() and agent.restarts == 0
