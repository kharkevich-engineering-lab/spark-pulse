"""The control node runs an agent too, and it is the same binary.

This file is short on purpose. It contains no transport, no alternative code
path and no local branch — it mints a token for the control node, runs the
*ordinary* enrolment against loopback, and starts the *ordinary* agent
process dialling loopback. That is the whole thing.

§7 of the plan is why. Every orchestrator surveyed treats one node as a
degenerate configuration rather than a special case, and none of them selects
a local implementation per call: Swarm's manager runs its own agent over a
loopback transport speaking the identical protocol, k3s aims the ordinary
remote join path at localhost, and Nomad seeds the client's server list with
the local address so a colocated client goes over loopback like any other. The
one system that had a distinct single-node path deleted it.

The cost of getting this wrong is already documented in this repository. The
previous boundary had a host argument defaulting to empty meaning "local", and
the contract test written to catch drift hardcoded a remote address — so the
local branch of the remote service was never exercised, and thirteen call
sites queried the control node while claiming to reach a worker. There is no
local branch here to leave untested.

**It is a child process, not an in-process object**, and that is the whole
point of the arrangement rather than an implementation detail: the control
node runs the identical binary its peers run, so there is exactly one agent
implementation in the system and no way for a "local" one to drift from the
one that ships.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

from spark_pulse.agent.bundle import host_binary
from spark_pulse.agent.server import ControlPlaneServer
from spark_pulse.agent.store import AgentIdentity
from spark_pulse.tools.redaction import redact_text

logger = logging.getLogger(__name__)

__all__ = ["LocalAgent", "start_local_agent", "CONTROL_NODE_NAME"]

#: The operator-facing label for the control node. A *label*: identity is the
#: server-minted uuid, the same as for every peer, so a rename does not
#: re-enroll it and two clusters do not collide on a name.
CONTROL_NODE_NAME = "control"

#: How long enrolment is given before it is called a failure. It is one CSR
#: signature over loopback; ten seconds is already generous.
ENROLL_TIMEOUT = 30.0


#: Seconds to wait before starting the agent again after it died, by how many
#: times in a row it has. The last value repeats.
RESTART_BACKOFF = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)

#: An agent that stayed up this long was healthy: its next death starts the
#: backoff over.
HEALTHY_AFTER_SECONDS = 60.0

#: How long a hand-over (a clean exit) waits before the next agent starts.
HANDOVER_PAUSE_SECONDS = 1.0

#: A running agent that has not been on the control plane's stream for this
#: long is reported as running but not connected. It covers a normal start and
#: a control plane that restarted under it (the agent redials with a backoff).
CONNECT_GRACE_SECONDS = 120.0

#: How often the supervisor looks at whether the agent is connected.
OBSERVE_SECONDS = 5.0

#: This many deaths in a row, and the control plane says the agent keeps dying.
KEEPS_DYING_AFTER = 3

#: What of the agent's own output reaches our log: this many lines a minute,
#: each cut to this many characters. The rest is counted and said once.
LOG_LINES_PER_MINUTE = 30
LOG_LINE_MAX = 1000
LOG_WINDOW_SECONDS = 60.0

#: How long to look again while another agent holds the control node's stream.
REPLACED_POLL_SECONDS = 5.0

#: The prefix on every line of the agent's output in our log.
LOG_PREFIX = "[control agent]"


class LocalAgent:
    """The control node's own agent, and the process running it.

    It also keeps the agent running: a process that exits is started again
    after a backoff, and the control plane says so when it keeps happening.
    Its output goes to our log, read as fast as it comes so the agent can
    never block on a full pipe.
    """

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        node_id: str,
        *,
        respawn: Callable[[], Awaitable[asyncio.subprocess.Process]] | None = None,
        connected: Callable[[], bool] | None = None,
    ):
        self.process: Any = process
        self._node_id = node_id
        self._respawn = respawn
        self._connected = connected
        self._stopping = False
        self._handed_over = False
        self._spawned_at = time.monotonic()
        self.started_at = time.time()
        self.restarts = 0
        self.consecutive_exits = 0
        self.last_exit_code: int | None = None
        self.last_exit_at: float | None = None
        self._pump_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._observe_task: asyncio.Task | None = None
        #: Last time the agent was seen on the stream (a start counts as seen,
        #: which is what gives a new process its grace).
        self._last_connected = time.monotonic()
        self._pump_output()

    @property
    def node_id(self) -> str:
        return self._node_id

    # ── Its output ───────────────────────────────────────────────────────

    def _pump_output(self) -> None:
        stream = self.process.stdout
        if stream is not None:
            self._pump_task = asyncio.create_task(_pump(stream))

    # ── Keeping it running ───────────────────────────────────────────────

    def supervise(self) -> None:
        """Start watching the process. Without a way to start it again (a
        process handed in by a test) this watches nothing."""
        if self._respawn is not None and self._watch_task is None:
            self._watch_task = asyncio.create_task(self._watch())
            self._observe_task = asyncio.create_task(self._observe())

    def _recovered(self) -> bool:
        """Up for a healthy run and on the stream: whatever killed it is past."""
        if self.process.returncode is not None:
            return False
        if time.monotonic() - self._spawned_at < HEALTHY_AFTER_SECONDS:
            return False
        return self._connected() if self._connected else True

    @property
    def keeps_dying(self) -> bool:
        """Dying in a row, and not yet up for a healthy run since."""
        return self.consecutive_exits >= KEEPS_DYING_AFTER and not self._recovered()

    @property
    def unreachable(self) -> bool:
        """Running, but off the stream for longer than the grace: an agent
        that retries for ever inside its process (a refused certificate)."""
        if self._connected is None or self.process.returncode is not None:
            return False
        if self._connected():
            return False
        since = max(self._last_connected, self._spawned_at)
        return time.monotonic() - since > CONNECT_GRACE_SECONDS

    async def _observe(self) -> None:
        while not self._stopping:
            await asyncio.sleep(OBSERVE_SECONDS)
            if self._connected is not None and self._connected():
                self._last_connected = time.monotonic()
            if self.consecutive_exits and self._recovered():
                self.consecutive_exits = 0

    def health(self) -> dict[str, Any]:
        """What the detailed health answer says about this agent."""
        return {
            "running": self.process.returncode is None,
            "connected": bool(self._connected()) if self._connected else None,
            "restarts": self.restarts,
            "consecutive_exits": self.consecutive_exits,
            "last_exit_code": self.last_exit_code,
            "last_exit_at": self.last_exit_at,
            "keeps_dying": self.keeps_dying,
            "unreachable": self.unreachable,
        }

    async def _watch(self) -> None:
        while not self._stopping:
            code = await self.process.wait()
            if self._stopping:
                return
            ran = time.monotonic() - self._spawned_at
            self.last_exit_code, self.last_exit_at = code, time.time()
            if code == 0 and (ran >= HEALTHY_AFTER_SECONDS or not self._handed_over):
                # A clean exit is how an update hands over: say so and start
                # the new one at once, never as a failure. Only the first one,
                # or one after a healthy run: an agent that exits cleanly again
                # right after its start is dying, and takes the backoff below.
                self._handed_over = True
                self.consecutive_exits = 0
                delay = HANDOVER_PAUSE_SECONDS
                logger.info(
                    "the control node's agent exited cleanly; starting it again"
                )
            else:
                self.consecutive_exits = (
                    1 if ran >= HEALTHY_AFTER_SECONDS else self.consecutive_exits + 1
                )
                n = self.consecutive_exits
                delay = RESTART_BACKOFF[min(n, len(RESTART_BACKOFF)) - 1]
                # The first death, the one that makes it a pattern, then every
                # tenth: a flapping agent writes a line a minute at the most.
                loud = n == 1 or n == KEEPS_DYING_AFTER or n % 10 == 0
                (logger.warning if loud else logger.debug)(
                    "the control node's agent exited with %s after %.0fs%s; "
                    "starting it again in %.0fs",
                    code,
                    ran,
                    (
                        f" ({n} in a row, it keeps dying)"
                        if n >= KEEPS_DYING_AFTER
                        else ""
                    ),
                    delay,
                )
            await asyncio.sleep(delay)
            # Another agent already holds the control node's stream (an update
            # put one there on purpose): leave it be and look again later.
            while (
                not self._stopping and self._connected is not None and self._connected()
            ):
                await asyncio.sleep(REPLACED_POLL_SECONDS)
            if self._stopping:
                return
            try:
                assert self._respawn is not None
                self.process = await self._respawn()
            except Exception as exc:  # noqa: BLE001 — try again after the backoff
                # Not counted here: the stand-in below ends at once and the
                # next turn of the loop counts it, so it counts once.
                logger.warning("could not start the control node's agent: %s", exc)
                # Stand in for a process that has already ended, so the loop
                # waits out its backoff and tries again.
                self.process = _Ended()
                self._spawned_at = time.monotonic()
                continue
            self.restarts += 1
            self._spawned_at = time.monotonic()
            self._last_connected = self._spawned_at
            self._pump_output()

    async def stop(self) -> None:
        """Terminate, and wait.

        SIGTERM rather than a kill, so the agent closes its stream and the hub
        reads a clean end rather than a node that vanished — the same signal
        systemd sends, exercised on every shutdown here.
        """
        self._stopping = True
        for task in (self._watch_task, self._observe_task):
            if task is not None:
                task.cancel()
        try:
            await self._terminate()
        finally:
            if self._pump_task is not None:
                self._pump_task.cancel()

    async def _terminate(self) -> None:
        if self.process.returncode is not None:
            return
        try:
            self.process.terminate()
        except ProcessLookupError:  # pragma: no cover — it already exited
            return
        try:
            await asyncio.wait_for(self.process.wait(), timeout=10)
        except asyncio.TimeoutError:  # pragma: no cover — it should stop
            logger.warning("the control node's agent did not stop; killing it")
            self.process.kill()
            await self.process.wait()


class _Ended:
    """A process that is already over: what the watcher waits on after a start
    that failed, so the failure is retried on the same backoff."""

    returncode = 1
    stdout = None

    async def wait(self) -> int:
        return 1


async def _pump(stream: asyncio.StreamReader) -> None:
    """Copy the agent's output into our log, never letting its pipe fill.

    At most :data:`LOG_LINES_PER_MINUTE` lines a minute are written; the rest
    are read and counted, and the count is said once the minute ends.
    """
    loop = asyncio.get_running_loop()
    window = loop.time()
    written = dropped = 0
    try:
        while True:
            try:
                raw = await stream.readline()
            except ValueError:  # a line over the reader's limit: skip it
                dropped += 1
                continue
            if not raw:
                break
            now = loop.time()
            if now - window >= LOG_WINDOW_SECONDS:
                if dropped:
                    logger.warning(
                        "%s %d more lines were not logged in the last minute",
                        LOG_PREFIX,
                        dropped,
                    )
                window, written, dropped = now, 0, 0
            text = redact_text(raw.decode(errors="replace").rstrip())[:LOG_LINE_MAX]
            if not text:
                continue
            if written < LOG_LINES_PER_MINUTE:
                written += 1
                logger.info("%s %s", LOG_PREFIX, text)
            else:
                dropped += 1
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — still drain it: a full pipe stops the agent
        logger.warning("%s its output can no longer be logged", LOG_PREFIX)
        try:
            while await stream.read(65536):
                pass
        except Exception:  # noqa: BLE001
            pass


async def start_local_agent(
    server: ControlPlaneServer,
    *,
    directory: Path | str | None = None,
    docker_service: Any | None = None,
    host: str = "127.0.0.1",
    name: str = CONTROL_NODE_NAME,
    node_id: str = "",
    heartbeat_interval: float | None = None,
    wait: float | None = 10.0,
    binary: Path | None = None,
) -> LocalAgent:
    """Enroll (once) and run the control node's agent against loopback.

    Idempotent across restarts: an identity already on disk is reused, so a
    control plane that restarts does not re-enroll itself and does not
    accumulate a new uuid per start. That is the "detect an existing identity
    and either converge or refuse loudly" rule of §3.1 applied to ourselves —
    and applying it to ourselves is how it stays honest.

    ``node_id`` is the control node's *registry* id. Passing it is what keeps
    this machine from having two identities — one the node registry minted at
    startup, one enrolment would have minted a moment later — which would then
    have to be joined by address, and address is exactly the key that stops
    being unique the moment anything is renumbered.
    """
    del docker_service, heartbeat_interval  # the agent finds its own Docker
    directory = Path(directory) if directory else server.directory / "local-agent"
    executable = Path(binary) if binary else host_binary()

    identity = AgentIdentity.load(directory)
    entry = server.ledger.get(identity.node_id) if identity is not None else None
    stale = identity is not None and bool(node_id) and identity.node_id != node_id
    denied = entry is not None and entry.state == "denied"
    if identity is None or entry is None or stale or denied:
        # Never enrolled; enrolled against a CA/ledger that is gone (a fresh
        # control-plane state directory, say); holding an identity the node
        # registry no longer agrees with; or denied by our own ledger. All four
        # need a new identity, and all four go through the same enrollment a
        # remote node goes through.
        #
        # Re-enrolling *ourselves* is safe in a way re-enrolling a peer is not:
        # the identity lives on this disk, the transport is loopback, and no
        # other machine has to be told. That asymmetry is why re-enrolment is
        # automatic here and never automatic there.
        #
        # The denied case is the one that matters in the field. The ledger
        # denies a node whose hardware fingerprint moved, and *surfaces it for
        # a human decision* — for a peer, the right thing. For the control node
        # there is nobody to surface it to: a denied control node is a control
        # plane that exits at startup, forever, and the page that would show
        # the decision never loads. This machine is the one running the ledger;
        # if it is reimaged, the ledger went with it. So the decision is made
        # here, said out loud, and the identity is re-minted under the same id.
        if denied:
            logger.warning(
                "the control node's agent (%s) was denied by its own ledger — %s — "
                "re-enrolling it under the same id",
                identity.node_id,
                entry.denied_reason or "no reason recorded",
            )
            server.ledger.remove(identity.node_id)
        if identity is not None:
            identity.destroy()
        minted = await _enroll(server, executable, directory, host, name, node_id)
        logger.info("control node enrolled as %s", minted)
        identity = AgentIdentity.load(directory)
        if identity is None:  # pragma: no cover — enrolment wrote nothing
            raise RuntimeError("the agent reported enrolment but wrote no identity")

    argv = [
        str(executable),
        "--control",
        server.session_target(host),
        "--dir",
        str(directory),
    ]

    async def spawn() -> asyncio.subprocess.Process:
        # One pipe for both streams, read as it fills: DEVNULL threw away the
        # only account of why this agent died.
        return await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=2**16,
        )

    process = await spawn()
    agent = LocalAgent(
        process,
        identity.node_id,
        respawn=spawn,
        connected=lambda: server.hub.is_connected(identity.node_id),
    )
    if wait:
        await _wait_connected(server, identity.node_id, agent, wait)
    agent.supervise()
    return agent


async def _enroll(
    server: ControlPlaneServer,
    executable: Path,
    directory: Path,
    host: str,
    name: str,
    node_id: str,
) -> str:
    """Spend a token under ``--enroll-only``, exactly as the installer does."""
    from spark_pulse.agent.bootstrap import enrollment_window

    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    bundle = directory / "ca.bootstrap.pem"
    bundle.write_bytes(server.trust_bundle_pem)
    token_file = directory / "token"
    # A file, not an argument: an argument is visible in `ps(1)` to every user.
    # 0600 from the moment it exists, for the same reason — the SSH installer
    # uploads its token at 0600 and this is the same secret with the same life,
    # so it does not get to be the one written at the umask's mercy.
    fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(server.mint_token(name, node_id=node_id) + "\n")
    try:
        async with enrollment_window(server):
            process = await asyncio.create_subprocess_exec(
                str(executable),
                "--control",
                server.session_target(host),
                "--enroll-target",
                server.enrollment_target(host),
                "--token-file",
                str(token_file),
                "--trust-bundle",
                str(bundle),
                "--pin",
                server.trust_bundle_pin,
                "--dir",
                str(directory),
                "--name",
                name,
                "--enroll-only",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(
                process.communicate(), timeout=ENROLL_TIMEOUT
            )
    finally:
        token_file.unlink(missing_ok=True)
        bundle.unlink(missing_ok=True)
    if process.returncode != 0:
        raise RuntimeError(
            "the control node could not enroll its own agent: "
            f"{err.decode(errors='replace').strip()[:600]}"
        )
    return out.decode().strip()


async def _wait_connected(
    server: ControlPlaneServer, node_id: str, agent: LocalAgent, timeout: float
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if server.hub.is_connected(node_id):
            return
        if agent.process.returncode is not None:
            raise RuntimeError(
                f"the control node's agent exited with {agent.process.returncode} "
                "before it connected"
            )
        await asyncio.sleep(0.05)
    await agent.stop()
    raise RuntimeError(f"the control node's agent ({node_id}) never connected")
