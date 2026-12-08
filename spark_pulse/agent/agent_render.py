"""The texts the agent installs, as the agent itself renders them (#359).

``spark-pulse-agent render`` is the one place the sudoers drop-ins and the user
unit are written. The doctor compares a node's drop-ins with what the shipped
binary says they should be, rather than with a second copy of the rules kept in
Python.

The Python renderers in :mod:`spark_pulse.agent.bootstrap` still exist because
the SSH install writes through them until it runs the agent's installer
(#360); they are the fallback here only for a machine that has no agent binary
it can execute (a development laptop), and a test holds both to the same
fixtures.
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
    ``None`` when this machine has no agent it can run (the caller falls back).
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
