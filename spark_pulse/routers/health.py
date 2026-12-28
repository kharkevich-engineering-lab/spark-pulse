"""Whether the control plane is working: the detailed answer behind ``/health``.

``/health`` is liveness and stays open. This is under ``/api``, so it is
behind the same sign-in as the rest of the API when that is on.
"""

from __future__ import annotations

from fastapi import APIRouter

from spark_pulse.tools import control_health

router = APIRouter(prefix="/api/health", tags=["health"])


@router.get("")
def get_health_detail():
    """The database, each leader loop, the control node's agent and the scheduler."""
    return control_health.detail()
