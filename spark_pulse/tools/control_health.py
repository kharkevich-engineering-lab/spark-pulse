"""Whether the control plane itself is healthy, in detail.

``/health`` stays a constant (a load balancer and the installer ask it, and a
liveness answer must not depend on anything that can be slow). This is the
answer for a person or a tool: the database answers, every leader loop passed
lately, and the control node's own agent is running. It is read from memory
and one ``SELECT 1``; it asks no node anything.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from sqlalchemy import text

from spark_pulse.tools import leadership
from spark_pulse.tools.redaction import first_line

logger = logging.getLogger(__name__)

#: How long the agent may stay down, between a death and its restart, before
#: that is a problem and not the backoff doing its work.
AGENT_DOWN_GRACE_SECONDS = 30.0


#: How long the database probe may take before the answer is "no answer".
DATABASE_TIMEOUT_SECONDS = 3.0

_probe_lock = threading.Lock()
_probe_done: threading.Event | None = None
_probe_last: tuple[dict[str, Any], float] | None = None


def _probe(done: threading.Event) -> None:
    """One ``SELECT 1``, on a thread of its own so a hung database cannot hold
    the request; its answer is kept for whoever asks while it runs."""
    global _probe_last
    from spark_pulse.db import session_scope

    began = time.monotonic()
    try:
        with session_scope() as db:
            db.execute(text("SELECT 1"))
        answer: dict[str, Any] = {
            "ok": True,
            "ms": round((time.monotonic() - began) * 1000, 1),
        }
    except Exception as exc:  # noqa: BLE001 — the answer is the failure
        # The type and a first redacted line: a driver's message can carry a
        # connection string.
        answer = {"ok": False, "error": f"{type(exc).__name__}: {first_line(str(exc))}"}
    with _probe_lock:
        _probe_last = (answer, time.monotonic())
    done.set()


def _database() -> dict[str, Any]:
    """The database's answer. At most one probe runs at a time and none waits
    longer than :data:`DATABASE_TIMEOUT_SECONDS`; a caller that finds one still
    running gets the last answer with its age, so polls never pile up."""
    global _probe_done, _probe_last
    with _probe_lock:
        if _probe_done is not None and not _probe_done.is_set():
            last = _probe_last
            if last is None:
                return {"ok": False, "error": "no answer yet", "age_seconds": 0.0}
            return {**last[0], "age_seconds": round(time.monotonic() - last[1], 1)}
        done = _probe_done = threading.Event()
    threading.Thread(
        target=_probe, args=(done,), name="health-probe", daemon=True
    ).start()
    if done.wait(DATABASE_TIMEOUT_SECONDS):
        with _probe_lock:
            assert _probe_last is not None
            return dict(_probe_last[0])
    answer = {
        "ok": False,
        "error": f"no answer in {DATABASE_TIMEOUT_SECONDS:.0f} s",
    }
    with _probe_lock:
        if not done.is_set():
            _probe_last = (answer, time.monotonic())
    return {**answer, "age_seconds": 0.0}


def _local_agent(now: float) -> tuple[dict[str, Any] | None, bool]:
    """The control node's own agent, and whether it is a problem."""
    from spark_pulse.agent import runtime as agent_runtime

    current = agent_runtime.current()
    local = getattr(current, "local", None) if current is not None else None
    report = getattr(local, "health", None)
    if report is None:
        return None, False  # none runs here (control-only, or simulation)
    info = report()
    down_for = now - info["last_exit_at"] if info["last_exit_at"] else 0.0
    bad = (
        bool(info["keeps_dying"])
        or bool(info.get("unreachable"))
        or (not info["running"] and down_for > AGENT_DOWN_GRACE_SECONDS)
    )
    return info, bad


def detail(now: float | None = None) -> dict[str, Any]:
    """The detailed health answer: ``status`` is ``ok`` or ``degraded``, and
    ``problems`` names each thing that is wrong (kind, name, why)."""
    now = time.time() if now is None else now
    problems: list[dict[str, str]] = []

    database = _database()
    if not database["ok"]:
        problems.append(
            {"kind": "database", "name": "database", "why": database["error"]}
        )

    loops = leadership.loop_health(now)
    for loop in loops:
        if loop["status"] != "ok":
            problems.append(
                {
                    "kind": "loop",
                    "name": str(loop["name"]),
                    "why": str(loop["status"]),
                }
            )

    agent, agent_bad = _local_agent(now)
    if agent_bad and agent is not None:
        problems.append(
            {
                "kind": "agent",
                "name": "control-node-agent",
                "why": (
                    "dying"
                    if agent["keeps_dying"]
                    else "unreachable" if agent.get("unreachable") else "down"
                ),
            }
        )

    scheduler = next((loop for loop in loops if loop["name"] == "reconciler"), None)
    return {
        "status": "degraded" if problems else "ok",
        "role": leadership.role(),
        "problems": problems,
        "database": database,
        "loops": loops,
        "local_agent": agent,
        "scheduler": scheduler,
    }
