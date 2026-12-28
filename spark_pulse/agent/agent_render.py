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

#: The agent's exit status for a drop-in the target's sudo cannot take.
NOT_WRITABLE_STATUS = 3


class NotWritable(RuntimeError):
    """The agent binary rendered nothing because the target's sudo cannot take
    this drop-in (``sudo -V`` older than 1.9.10, sudo-rs, or unreadable). Not a
    broken render: the caller warns and writes the other drop-ins."""


class RenderFailed(RuntimeError):
    """The agent binary exists and could not render: the reason is the message
    (its own stderr, a timeout, the binary refusing to start). Not the same
    thing as having no binary, which is ``None``."""


def _render(args: list[str], what: str) -> str | None:
    """Run ``spark-pulse-agent render <args>``. ``None`` only when there is no
    agent binary to run; every other failure raises :class:`RenderFailed`."""
    try:
        binary = agent_bundle.host_binary()
    except agent_bundle.MissingAgentBinary:
        return None
    try:
        done = subprocess.run(
            [str(binary), "render", *args],
            capture_output=True,
            text=True,
            timeout=RENDER_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RenderFailed(
            f"{binary} did not render {what} within {RENDER_TIMEOUT:.0f}s"
        ) from None
    except (OSError, subprocess.SubprocessError) as exc:
        raise RenderFailed(
            f"{binary} could not be run to render {what}: {exc}"
        ) from exc
    if done.returncode == NOT_WRITABLE_STATUS:
        raise NotWritable(done.stderr.strip().removeprefix("spark-pulse-agent: "))
    if done.returncode != 0:
        logger.warning("the agent could not render %s: %s", what, done.stderr.strip())
        raise RenderFailed(
            f"{binary} could not render {what}: "
            f"{done.stderr.strip() or f'exit status {done.returncode}'}"
        )
    return done.stdout


def sudoers(kind: str, user: str, *, sudo_version: str | None = None) -> str | None:
    """The drop-in ``kind`` for ``user`` as the shipped agent renders it, or
    ``None`` when this machine has no agent it can run. Raises
    :class:`RenderFailed` when it has one and the render failed, and
    :class:`NotWritable` when the sudo it is written for cannot take it.

    ``sudo_version`` is the first line of ``sudo -V`` **on the machine the
    drop-in is for** (an empty string: it could not be read). Without it the
    agent writes for the sudo of the machine this runs on, which is right only
    for a drop-in that stays here; whoever renders for another machine must say
    that machine's."""
    args = ["sudoers", kind, "--user", user]
    if sudo_version is not None:
        args += ["--sudo-version", sudo_version]
    return _render(args, f"the {kind} sudoers drop-in")


def unit(user: str, home: str, control: str, name: str = "") -> str | None:
    """The user unit for ``user``'s ``home`` as the shipped agent renders it, or
    ``None`` when this machine has no agent it can run. Raises
    :class:`RenderFailed` when it has one and the render failed."""
    return _render(
        [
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
        "the unit",
    )
