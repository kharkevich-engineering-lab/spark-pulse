"""The synchronous face of :class:`NodeOperations`.

The control plane's callers — the orchestrator, reconciliation, the health
validator, the image cache — are synchronous, and run on the AnyIO worker
threads FastAPI hands to sync endpoints and ``run_in_threadpool``. The agent
transport is asynchronous and lives on the app's event loop. This file is the
bridge between them, and it is the *only* one: every other module keeps the
shape it already has.

**Why a bridge rather than two implementations.** A second, synchronous client
speaking the same protocol is exactly the arrangement
``docs/design/transport-reexamined.md`` §5.1 measured the cost of — thirty semantic
divergences between two hand-written services, three of them live bugs. There
is one client. :class:`AgentNodeService` builds no commands, parses no
results, and knows nothing about the wire; it forwards to
:class:`~spark_pulse.agent.operations.NodeOperations` and waits.

**Why it refuses to run on the loop thread.** ``run_coroutine_threadsafe``
blocks the calling thread until the coroutine finishes. Called from the thread
running the loop, that thread is the one that has to *make* it finish, so it
hangs — silently, with no traceback, until something times out. A hang that
takes an hour to diagnose is worse than an exception that names the mistake,
so calling from a thread with a running loop raises immediately and says to
await :class:`NodeOperations` directly.

**Three outcomes, still three.** ``NodeUnreachable`` and ``NodeOperationError``
cross this boundary untouched, because the distinction between them is the
reason the transport exists. The one thing translated is a small, explicit set
of failures that are part of the container service's contract — a cancelled
pull is ``PullCancelled`` here just as it is on the node — so a caller written
against ``DockerService`` behaves identically against a remote node.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from concurrent.futures import Future, TimeoutError as FutureTimeout
from typing import Any, Callable, Coroutine

from spark_pulse.agent.errors import NodeOperationError
from spark_pulse.agent.hub import DEFAULT_COMMAND_TIMEOUT, AgentHub
from spark_pulse.agent.operations import NodeOperations, stop_deadline
from spark_pulse.config import config
from spark_pulse.tools.node_service import (
    LIST_PROBE_TIMEOUT,
    STATUS_PROBE_TIMEOUT,
    status_timeout,
)
from spark_pulse.tools.docker import (
    PULL_PROGRESS_INTERVAL,
    ContainerInfo,
    ContainerMetadata,
    ExecResult,
    PullCancelled,
    PullStalled,
)

logger = logging.getLogger(__name__)

__all__ = ["AgentNodeService", "CONTRACT_EXCEPTIONS", "PULL_TIMEOUT", "RESULT_MARGIN"]

#: Remote failures that are part of the container service's published
#: contract, and the local class each is re-raised as. Callers already catch
#: these by type — ``native_runtime`` catches ``PullCancelled`` in two places
#: and ``images`` in a third — so a remote pull that is cancelled has to look
#: the same as a local one or those handlers stop firing.
#:
#: Everything absent from this table stays a :class:`NodeOperationError`. That
#: is deliberate: a table that grew to cover every exception would be a second
#: copy of the node's error taxonomy, drifting from it.
CONTRACT_EXCEPTIONS: dict[str, type[BaseException]] = {
    "PullCancelled": PullCancelled,
    "PullStalled": PullStalled,
}

#: Added to a command's own deadline before the *thread* stops waiting. The
#: hub already resolves every call within its deadline, so this margin is only
#: ever spent if the hub itself is wedged — in which case a thread that waits
#: forever is a leaked worker, and this turns it into an error.
RESULT_MARGIN = 30.0
#: What one fabric op may take is derived, not guessed (:func:`fabric_timeout`).
#: These are the Rust side's numbers, held in step by ``tests/test_helper_fabric.py``:
#: the helper's ``ConfigureFabricPort`` action timeout, the margin its client
#: adds to wait for the reply, and the agent's read-back (``ip``, ``ping``) bound.
FABRIC_ACTION_SECONDS = 60.0
FABRIC_CLIENT_MARGIN_SECONDS = 5.0
FABRIC_READBACK_SECONDS = 10.0
#: The agent's bound on one `sudo nmcli` (the fallback path).
FABRIC_NMCLI_SECONDS = 30.0
#: `nmcli` calls the sudo path makes per port: quieting a competing profile
#: (modify, down), adding or modifying ours, bringing it up.
FABRIC_SUDO_CALLS_PER_PORT = 4
#: The sudo path also visits every existing profile (up to three calls each:
#: the binding lookup, modify, down). The agent knows how many there are and the
#: control plane does not, so this is a generous constant: a node with more
#: profiles than this competing on its ports is not one the wait is sized for.
FABRIC_ASSUMED_PROFILES = 10
FABRIC_SUDO_CALLS_PER_PROFILE = 3
#: What an op that needs no derivation gets (an agent update).
FABRIC_TIMEOUT = 120.0


def fabric_timeout(ports: int, peers: int) -> float:
    """The worst case for configuring ``ports`` ports and pinging ``peers``.

    Through the helper, every port is validated (one call) and then changed
    (another), and either may wait the helper's full action timeout plus the
    client's margin. A validation that times out hands the whole job to the sudo
    path instead, so the other worst case is one such wait, then the profile
    listing, up to :data:`FABRIC_ASSUMED_PROFILES` existing profiles and every
    port's ``nmcli`` calls. Then each port is read back and each peer pinged, each
    bounded. The larger of the two paths, never less than :data:`FABRIC_TIMEOUT`.
    """
    per_call = FABRIC_ACTION_SECONDS + FABRIC_CLIENT_MARGIN_SECONDS
    helper = 2 * ports * per_call
    sudo = (
        per_call
        + FABRIC_NMCLI_SECONDS
        + FABRIC_ASSUMED_PROFILES * FABRIC_SUDO_CALLS_PER_PROFILE * FABRIC_NMCLI_SECONDS
        + ports * FABRIC_SUDO_CALLS_PER_PORT * FABRIC_NMCLI_SECONDS
    )
    derived = max(helper, sudo) + (ports + peers) * FABRIC_READBACK_SECONDS
    return max(FABRIC_TIMEOUT, derived)


#: A pull is the one command whose honest duration is hours. A 26 GB engine
#: image over a 20 MB/s link is half an hour, over a bad Wi-Fi link several;
#: against the 900s default the control plane gave up on pulls that were
#: still moving and filed a *progressing* download as a failed node. What
#: bounds a dead pull is the node's stall watchdog below — silence, not
#: slowness — so this only has to be longer than any pull that is working.
PULL_TIMEOUT = 4 * 60 * 60.0


class AgentNodeService:
    """Container operations on one node, over its agent, synchronously.

    Satisfies :class:`~spark_pulse.tools.node_service.NodeService`. Built for
    one node at construction; no method takes a node.
    """

    def __init__(
        self,
        hub: AgentHub,
        node_id: str,
        loop: asyncio.AbstractEventLoop,
        *,
        timeout: float | None = None,
        label: str = "",
    ):
        self.ops = NodeOperations(hub, node_id, timeout=timeout)
        self.node_id = node_id
        self.loop = loop
        self.label = label or node_id

    def __repr__(self) -> str:  # pragma: no cover — diagnostics only
        return f"<AgentNodeService {self.label}>"

    # ── The bridge ───────────────────────────────────────────────────────

    def _run(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        """Run ``coro`` on the control plane's loop and wait for its value.

        The coroutine is closed rather than leaked if the guard below fires,
        so a misuse does not also produce a "never awaited" warning pointing
        somewhere unhelpful.
        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            coro.close()
            raise RuntimeError(
                f"AgentNodeService.{coro.__qualname__.split('.')[-1]} was called from "
                "a thread with a running event loop, which would deadlock. Await "
                "spark_pulse.agent.operations.NodeOperations directly instead, or "
                "call this from a worker thread (asyncio.to_thread)."
            )
        future: Future[Any] = asyncio.run_coroutine_threadsafe(coro, self.loop)
        deadline = (
            (self.ops.timeout or DEFAULT_COMMAND_TIMEOUT)
            if timeout is None
            else timeout
        )
        try:
            return future.result(deadline + RESULT_MARGIN)
        except NodeOperationError as exc:
            translated = CONTRACT_EXCEPTIONS.get(exc.error_type)
            if translated is None:
                raise
            raise translated(exc.error_message) from None
        except FutureTimeout:
            # Not NodeUnreachable: the hub guarantees it resolves within the
            # command deadline, so arriving here means the hub did not, and
            # saying "the node is unreachable" would blame the wrong machine.
            future.cancel()
            raise RuntimeError(
                f"the control plane's event loop did not answer within "
                f"{deadline + RESULT_MARGIN:g}s for {self.label}"
            ) from None

    # ── Lifecycle ────────────────────────────────────────────────────────

    def run_container(
        self,
        image: str,
        name: str,
        env_vars: dict[str, str],
        metadata: ContainerMetadata,
        privileged: bool = True,
        memory_limit_gb: float | None = None,
        shm_size_gb: float = 64,
        pids_limit: int = 4096,
        nofile_limit: int = 1048576,
        cache_dirs: list[str] | None = None,
        port_mappings: list[str] | None = None,
        entrypoint_clear: bool = True,
        detach: bool = True,
        command: str | list[str] | None = None,
        mounts: dict[str, str] | None = None,
        network_host: bool | None = None,
        ipc_host: bool = False,
        devices: list[str] | None = None,
        cap_add: list[str] | None = None,
        ulimits: dict[str, str] | None = None,
        auto_remove: bool = True,
        user: str | None = None,
    ) -> ContainerInfo:
        """Build and start a container carrying spark-pulse labels.

        Written out rather than taking ``**kwargs``, and every value forwarded
        rather than left to the node's default. The signature *is* the
        interface — a caller holds one of these without knowing which
        implementation it has, so a default that differs between them is a
        divergence nothing at the call site would reveal, and the contract
        test compares names and defaults for exactly that reason. Sending each
        value explicitly is what makes the two ends agree by construction
        instead of by both happening to hold the same constant.
        """
        return self._run(
            self.ops.run_container(
                image,
                name,
                env_vars,
                metadata,
                privileged=privileged,
                memory_limit_gb=memory_limit_gb,
                shm_size_gb=shm_size_gb,
                pids_limit=pids_limit,
                nofile_limit=nofile_limit,
                cache_dirs=cache_dirs,
                port_mappings=port_mappings,
                entrypoint_clear=entrypoint_clear,
                detach=detach,
                command=command,
                mounts=mounts,
                network_host=network_host,
                ipc_host=ipc_host,
                devices=devices,
                cap_add=cap_add,
                ulimits=ulimits,
                auto_remove=auto_remove,
                user=user,
            )
        )

    def ensure_directories(self, paths: Iterable[str]) -> list[str]:
        """Create bind-mount sources on the node. Returns the ones that failed."""
        return self._run(self.ops.ensure_directories(paths))

    def stop_container(self, name: str, timeout: int = 30) -> bool:
        """Stop and remove a container by name."""
        deadline = stop_deadline(timeout)
        return self._run(self.ops.stop_container(name, timeout), timeout=deadline)

    def get_container_status(self, name: str) -> dict[str, Any]:
        """Return ``{status, running, id, state, error}`` for a container."""
        # Longer inside `confirming_reads`: the read that decides a container
        # is gone must not time out on a node that is merely slow.
        bound = status_timeout()
        return self._run(self.ops.get_container_status(name, bound), timeout=bound)

    def exec_in_container(
        self,
        container: str | Any,
        command: str | list[str],
        detach: bool = False,
        timeout: int | None = None,
        user: str | None = None,
    ) -> ExecResult:
        """Execute a command inside a running container."""
        name = getattr(container, "name", container)
        return self._run(
            self.ops.exec_in_container(str(name), command, detach, timeout, user)
        )

    def get_logs(self, name: str, tail: int = 200) -> str:
        """Return the tail of a container's logs."""
        return self._run(self.ops.get_logs(name, tail))

    # ── Copying ──────────────────────────────────────────────────────────

    def copy_to_container(
        self,
        container: str,
        local_path: str,
        remote_path: str,
        timeout: int = 120,
    ) -> bool:
        """Copy a file (or a directory) into a container on the node."""
        return self._run(
            self.ops.copy_to_container(container, local_path, remote_path, timeout)
        )

    # ── Inspection ───────────────────────────────────────────────────────

    def list_managed_containers(
        self, labels: dict[str, str] | None = None
    ) -> list[ContainerInfo]:
        """Every spark-pulse managed container on the node, filtered by label."""
        return self._run(
            self.ops.list_managed_containers(labels), timeout=LIST_PROBE_TIMEOUT
        )

    def get_container_by_deployment(self, deployment: str) -> ContainerInfo | None:
        """The container carrying a deployment label, or None."""
        return self._run(
            self.ops.get_container_by_deployment(deployment),
            timeout=LIST_PROBE_TIMEOUT,
        )

    def get_container_by_recipe(self, recipe: str) -> list[ContainerInfo]:
        """Every container carrying a recipe label."""
        return self._run(
            self.ops.get_container_by_recipe(recipe), timeout=LIST_PROBE_TIMEOUT
        )

    # ── Images ───────────────────────────────────────────────────────────

    def image_exists(self, ref: str) -> bool:
        """Whether the image reference resolves on the node."""
        return self._run(self.ops.image_exists(ref), timeout=LIST_PROBE_TIMEOUT)

    def image_info(self, ref: str) -> dict[str, Any] | None:
        """``{id, size_bytes, created, repo_tags, repo_digests}`` or None."""
        return self._run(self.ops.image_info(ref), timeout=LIST_PROBE_TIMEOUT)

    def list_images(self) -> list[dict[str, Any]]:
        """Every image on the node, shaped like :meth:`image_info`."""
        return self._run(self.ops.list_images(), timeout=LIST_PROBE_TIMEOUT)

    def pull_image(
        self,
        ref: str,
        progress: Any | None = None,
        interval: float = PULL_PROGRESS_INTERVAL,
        cancel: Callable[[], bool] | None = None,
        stall_timeout: float | None = None,
        relay: str | None = None,
    ) -> dict[str, Any]:
        """Pull an image onto the node, reporting aggregated progress.

        ``progress`` is invoked on the control plane's **event loop** thread,
        not this one. Every current callback publishes an event or updates a
        dict, which is safe; a callback that blocks would stall the loop, so
        it must not.

        ``stall_timeout`` defaults to ``config.docker_pull_stall_timeout_seconds``,
        exactly as :class:`~spark_pulse.tools.docker.DockerService` does it.
        Leaving it unset sent no watchdog to the node at all, so a remote pull
        had nothing bounding silence and was instead cut off by the command
        deadline — which a slow but perfectly healthy pull also trips. Silence
        is what the node fails on; duration is not.
        """
        if stall_timeout is None:
            stall_timeout = float(config.docker_pull_stall_timeout_seconds)
        return self._run(
            self.ops.pull_image(
                ref,
                progress=progress,
                interval=interval,
                stall_timeout=stall_timeout,
                cancel=cancel,
                timeout=PULL_TIMEOUT,
                relay=relay,
            ),
            timeout=PULL_TIMEOUT,
        )

    def remove_image(self, ref: str, force: bool = False) -> bool:
        """Remove an image from the node. False when it was not there."""
        return self._run(self.ops.remove_image(ref, force))

    # ── Beyond the container service ─────────────────────────────────────

    def get_facts(self) -> Any:
        """Ask the node to describe itself, now, rather than reading a cache.

        Not part of :class:`NodeService`: nothing that holds a service
        generically calls it. It is here because a caller that has already
        resolved a node should not have to reach past the service it was
        handed to ask that node a question.
        """
        return self._run(self.ops.get_facts())

    def get_node_stats(
        self, include: Sequence[str] = (), stall_event_ms: int = 0
    ) -> Any:
        """What the node is doing right now.

        Same reasoning as :meth:`get_facts`: a caller holding a service for a
        node asks that node its own questions through it.
        """
        return self._run(self.ops.get_node_stats(include, stall_event_ms))

    def list_snapshot(
        self, repo_path: str, revision: str = "", deep: bool = False
    ) -> Any:
        """The files of one model snapshot on the node."""
        return self._run(self.ops.list_snapshot(repo_path, revision, deep))

    def remove_snapshot(self, repo_path: str, revision: str = "") -> Any:
        """Delete a model snapshot from the node."""
        return self._run(self.ops.remove_snapshot(repo_path, revision))

    def prune_snapshot(
        self, repo_path: str, revision: str, keep_paths: list[str], marker_json: str
    ) -> Any:
        """Cut one revision of a model down to the files named."""
        return self._run(
            self.ops.prune_snapshot(repo_path, revision, keep_paths, marker_json)
        )

    def download_snapshot(
        self,
        repo_path: str,
        model_id: str,
        revision: str,
        files: Any,
        **kwargs: Any,
    ) -> Any:
        """Download a model snapshot onto the node, from the Hub.

        ``progress`` and ``cancel`` are as for :meth:`pull_image`: the first is
        called on the control plane's loop, the second polled and turned into a
        ``Cancel`` the node reads between files.
        """
        from spark_pulse.agent.operations import DOWNLOAD_TIMEOUT

        return self._run(
            self.ops.download_snapshot(
                repo_path,
                model_id,
                revision,
                files,
                timeout=DOWNLOAD_TIMEOUT,
                **kwargs,
            ),
            timeout=DOWNLOAD_TIMEOUT,
        )

    def run_native(
        self,
        name: str,
        argv: list[str],
        env_vars: dict[str, str],
        metadata: ContainerMetadata,
    ) -> ContainerInfo:
        """Start an installed engine on a Mac as a launchd job."""
        return self._run(self.ops.run_native(name, argv, env_vars, metadata))

    def stop_native(self, name: str) -> bool:
        """Stop a Mac's run and remove it; ``False`` if it was not there or
        would not go."""
        from spark_pulse.agent.operations import NATIVE_STOP_TIMEOUT

        return self._run(self.ops.stop_native(name), timeout=NATIVE_STOP_TIMEOUT)

    def get_native_status(self, name: str) -> dict[str, Any]:
        """A Mac's run, in :meth:`get_container_status`'s shape."""
        return self._run(self.ops.get_native_status(name), timeout=STATUS_PROBE_TIMEOUT)

    def get_native_logs(self, name: str, tail: int = 200) -> str:
        """The tail of a Mac's run's output."""
        return self._run(self.ops.get_native_logs(name, tail))

    def list_native(self, labels: dict[str, str] | None = None) -> list[ContainerInfo]:
        """Every run on a Mac, filtered by label."""
        return self._run(self.ops.list_native(labels), timeout=LIST_PROBE_TIMEOUT)

    def get_artifact(self, name: str, sha256: str, entry: str) -> Any:
        """Whether an engine archive is on the node, and its program's path."""
        return self._run(self.ops.get_artifact(name, sha256, entry))

    def fetch_artifact(
        self,
        name: str,
        url: str,
        sha256: str,
        size_bytes: int,
        entry: str,
        *,
        progress: Any | None = None,
        cancel: Any | None = None,
    ) -> Any:
        """Bring an engine archive to the node, unless it is there.

        ``progress`` and ``cancel`` are as for :meth:`download_snapshot`.
        """
        from spark_pulse.agent.operations import DOWNLOAD_TIMEOUT

        return self._run(
            self.ops.fetch_artifact(
                name, url, sha256, size_bytes, entry, progress=progress, cancel=cancel
            ),
            timeout=DOWNLOAD_TIMEOUT,
        )

    def serve_snapshot(
        self,
        repo_path: str,
        revision: str,
        bind_addresses: list[str],
        ticket_verifier: bytes,
        ttl_seconds: int,
    ) -> Any:
        """Open a listener on the node to serve one snapshot to one peer."""
        return self._run(
            self.ops.serve_snapshot(
                repo_path, revision, bind_addresses, ticket_verifier, ttl_seconds
            )
        )

    def stop_serve(self, serve_id: str) -> bool:
        """Close a snapshot serve on the node."""
        return self._run(self.ops.stop_serve(serve_id))

    def scan_cache(self, paths: list[str]) -> Any:
        """Measure the engine caches on the node."""
        return self._run(self.ops.scan_cache(paths))

    def clean_cache(self, paths: list[str], include_hub: bool = False) -> Any:
        """Empty the engine caches on the node."""
        return self._run(self.ops.clean_cache(paths, include_hub))

    def compact_memory(
        self,
        drop_caches: bool = True,
        compact: bool = True,
        timeout: float | None = None,
    ) -> Any:
        """Drop caches and (unless ``compact`` is false) compact free memory."""
        return self._run(
            self.ops.compact_memory(drop_caches, compact, timeout), timeout=timeout
        )

    def set_memory_guard(self, mode: str, loading: list[str] | None = None) -> Any:
        """Set the node's memory guard to ``off``, ``warn`` or ``stop``, and
        say which deployments here are still loading."""
        return self._run(self.ops.set_memory_guard(mode, loading))

    def probe_outbound(
        self,
        registries: list[str],
        periodic: bool = False,
        hf_endpoints: list[str] | None = None,
        stop: bool = False,
    ) -> Any:
        """Check the node's reach of the Hub and registries (#295)."""
        return self._run(
            self.ops.probe_outbound(registries, periodic, hf_endpoints, stop)
        )

    def invoke_helper(
        self, unit: int, request: bytes, timeout: float | None = None
    ) -> Any:
        """Relay an encoded helper request to one of the node's helper units."""
        return self._run(
            self.ops.invoke_helper(unit, request, timeout), timeout=timeout
        )

    def get_helper_status(self) -> Any:
        """The node's helper, one reading per unit."""
        return self._run(self.ops.get_helper_status())

    def get_host_events(
        self, after_seq: int = 0, max_events: int = 0, boot_epoch: int = 0
    ) -> Any:
        """Host events after a cursor, from the agent's ring (#254)."""
        return self._run(self.ops.get_host_events(after_seq, max_events, boot_epoch))

    def probe_serve_process(self, container: str, patterns: list[str]) -> Any:
        """Whether a run's serve process is still in ``container`` (#354)."""
        return self._run(
            self.ops.probe_serve_process(container, patterns),
            timeout=LIST_PROBE_TIMEOUT,
        )

    def terminate_process(self, pid: int, force: bool = False) -> Any:
        """Signal one process on the node."""
        return self._run(self.ops.terminate_process(pid, force))

    def install_bundle(
        self, tarball: bytes, dir_name: str, version: str, retry_failed: bool = False
    ) -> Any:
        """Update this node's agent over its stream (no SSH)."""
        return self._run(
            self.ops.install_bundle(tarball, dir_name, version, retry_failed),
            timeout=FABRIC_TIMEOUT,
        )

    def configure_fabric(
        self,
        interfaces: list[tuple[str, str, str, int]],
        peers: list[tuple[str, str]],
    ) -> Any:
        """Apply this node's ConnectX fabric config through its agent."""
        # The hub's own deadline is what ends the wait (as "unknown", not as a
        # failure), so it is the derived one that is handed down.
        deadline = fabric_timeout(len(interfaces), len(peers))
        return self._run(
            self.ops.configure_fabric(interfaces, peers, timeout=deadline),
            timeout=deadline,
        )

    def diagnose(self, request: Any) -> Any:
        """The doctor's node-local reads, taken by the node's own agent."""
        return self._run(self.ops.diagnose(request))

    def check_node(self, request: Any, timeout: float | None = None) -> Any:
        """The node-local checks, judged by the node's own agent.

        ``timeout`` bounds the hub's wait for the reply (and so the work), where
        the caller has a deadline of its own; none takes the default.
        """
        return self._run(self.ops.check_node(request, timeout), timeout=timeout)
