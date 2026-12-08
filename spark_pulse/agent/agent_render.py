"""The texts the agent installs, as the agent itself renders them (#359).

``spark-pulse-agent render`` is the one place the sudoers drop-ins and the user
unit are written. The doctor compares a node's drop-ins with what the shipped
binary says they should be, rather than with a second copy of the rules kept in
Python.

There is no second copy: the SSH install runs the agent's own installer (#360),
and the control node's own drop-ins (:mod:`spark_pulse.agent.bootstrap`'s
``write_agent_dropins``) take their text from here. A machine with no agent
binary it can run gets ``None`` and its caller says it cannot.
"""

from __future__ import annotations

import logging
import subprocess

from spark_pulse.agent import bundle as agent_bundle

logger = logging.getLogger(__name__)

#: A render is a pure function of its arguments: ten seconds is for a binary
#: that hangs, not for work.
RENDER_TIMEOUT = 10.0


def sudoers(kind: str, user: str) -> str | None:
    """The drop-in ``kind`` for ``user`` as the shipped agent renders it, or
    ``None`` when this machine has no agent it can run.
    """
    try:
        binary = agent_bundle.host_binary()
    except agent_bundle.MissingAgentBinary:
        return None
    try:
        done = subprocess.run(
            [str(binary), "render", "sudoers", kind, "--user", user],
            capture_output=True,
            text=True,
            timeout=RENDER_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("the agent could not render the %s drop-in: %s", kind, exc)
        return None
    if done.returncode != 0:
        logger.warning(
            "the agent could not render the %s drop-in: %s", kind, done.stderr.strip()
        )
        return None
    return done.stdout


def unit(user: str, home: str, control: str, name: str = "") -> str | None:
    """The user unit for ``user``'s ``home`` as the shipped agent renders it, or
    ``None`` when this machine has no agent it can run."""
    try:
        binary = agent_bundle.host_binary()
    except agent_bundle.MissingAgentBinary:
        return None
    try:
        done = subprocess.run(
            [
                str(binary),
                "render",
                "unit",
                "--user",
                user,
                "--home",
                home,
                "--control",
                control,
                "--name",
                name,
            ],
            capture_output=True,
            text=True,
            timeout=RENDER_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("the agent could not render the unit: %s", exc)
        return None
    return done.stdout if done.returncode == 0 else None
