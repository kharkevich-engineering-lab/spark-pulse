"""Application configuration endpoint for SPA runtime config.

Serves the current app configuration to the frontend so it can
conditionally render UI elements (login button, features, etc.)
without needing separate builds.

See: https://kharkevich.org/2024/12/20/spa-runtime-config/
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from spark_pulse import tools
from spark_pulse.config import config
from spark_pulse.tools import is_simulation

router = APIRouter(prefix="/api/config", tags=["config"])


@router.get("")
def get_config(request: Request):
    """Return the current application configuration to the frontend."""
    agent_error = getattr(request.app.state, "agent_layer_error", None)
    return {
        # False when the agent transport did not start (a damaged term row):
        # no node can be reached, and `error` says what to repair.
        "agent_layer": {"available": agent_error is None, "error": agent_error},
        "auth_enabled": config.auth_enabled,
        "mcp_enabled": config.mcp_enabled,
        "benchmarking_enabled": config.benchmarking_enabled,
        "playground_enabled": config.playground_enabled,
        "assistant_enabled": config.assistant_enabled,
        # Whether the benchmark tool is installed, and the command when it is
        # not: the launcher says "install this" at the click.
        "benchmarking_tool": tools.benchmarking.tool_status(),
        "simulation_mode": is_simulation(),
        # `off` = control-only: no agent runs on this machine.
        "control_agent": config.control_agent,
    }
