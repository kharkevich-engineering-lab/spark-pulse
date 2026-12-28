"""The internal API: ask node X to do something, get an answer or "unknown".

:class:`NodeOperations` is bound to one node at construction and takes no node
argument on any method — the same shape as ``NodeService``, and for the same
reason. ``docs/design/transport-reexamined.md`` recorded what the old shape cost: a
host argument with an empty-string default meaning "this node" was passed by
thirteen call sites, and every one of them silently queried the control node
while claiming to reach a worker. A node identity that can be omitted will be
omitted.

Each method returns exactly what ``DockerService`` returns, because the agent
called ``DockerService`` and the codec carried its return value. Each raises
:class:`~spark_pulse.agent.errors.NodeOperationError` when the node ran the
operation and it failed, and
:class:`~spark_pulse.agent.errors.NodeUnreachable` when no answer came back.
Those three are the whole vocabulary.

These are coroutines. The control plane's synchronous ``NodeService`` callers
get a sync adapter over this in a later step — that adapter is the *only* new
code that task needs, because the operations, the shapes and the error
vocabulary are all settled here.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import logging
import os
import tarfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from spark_pulse.agent import agent_pb2 as pb
from spark_pulse.agent import codec
from spark_pulse.agent.errors import NodeOperationError
from spark_pulse.agent.hub import AgentHub
from spark_pulse.tools.docker import ContainerInfo, ContainerMetadata, ExecResult
from spark_pulse.tools.node_service import (
    LIST_PROBE_TIMEOUT,
    STATUS_PROBE_TIMEOUT,
)

logger = logging.getLogger(__name__)

__all__ = [
    "NodeOperations",
    "NODE_OPERATIONS",
    "CANCEL_POLL_INTERVAL",
    "DOWNLOAD_TIMEOUT",
    "NATIVE_STOP_TIMEOUT",
]

#: How often a ``cancel`` callback is polled while a pull is in flight. A
#: teardown wants the pull to stop promptly; the callback is cheap, and the
#: node stops on the first Cancel it sees.
CANCEL_POLL_INTERVAL = 0.5

#: How long a model download may run before the control plane stops waiting.
#: The node reports progress while it works and the result is what ends it; a
#: hundred gigabytes over a slow link is hours, not minutes.
DOWNLOAD_TIMEOUT = 12 * 60 * 60.0

#: How long stopping a Mac's run may take: launchd gives an engine 30 seconds
#: before it kills it, and the agent waits 35 for it to be gone.
NATIVE_STOP_TIMEOUT = 60.0

#: Every operation the protocol carries, in the order they appear below. The
#: fifteen ``NodeService`` methods plus ``copy_dir_to_container`` and
#: ``get_facts``; a test asserts this equals ``NODE_SERVICE_METHODS`` plus
#: those two, so an operation added to one and not the other fails.
NODE_OPERATIONS: tuple[str, ...] = (
    "run_container",
    "ensure_directories",
    "stop_container",
    "get_container_status",
    "exec_in_container",
    "copy_to_container",
    "get_logs",
    "list_managed_containers",
    "get_container_by_deployment",
    "get_container_by_recipe",
    "image_exists",
    "image_info",
    "list_images",
    "pull_image",
    "remove_image",
    "copy_dir_to_container",
    "get_facts",
)


#: What an agent lists in ``NodeFacts.capabilities`` when it honours
#: ``CompactMemory.skip_compaction``.
CAP_COMPACT_MEMORY_SKIP = "compact_memory_skip"

#: How long a call that needs to know what the agent lists waits for the facts
#: of an agent that has only just connected.
FACTS_WAIT_SECONDS = 3.0


#: Stopping a container, a budget for what the agent does (``stop_container`` in
#: ``agent/src/executor/containers.rs``): ask whether the GPU is in use (one
#: ``top``), stop with the grace, remove, and settle the GPU. It is a budget,
#: not a bound: a slow daemon can run past it, and then the caller waits no
#: longer and reads the stop as unknown. The settle's own limit is the Rust
#: side's (``gpu_settle::LONGEST``, held in step by
#: ``tests/test_stop_deadline.py``); the other two are what a busy daemon is
#: given for a read and for a forced remove. Without a deadline of its own the
#: stop waited the hub's 900 s on a node that was slow, and the reconciler with it.
STOP_READ_SECONDS = 10.0
STOP_REMOVE_SECONDS = 30.0
GPU_SETTLE_SECONDS = 6.0


def stop_deadline(grace: float | None) -> float:
    """How long to wait for a container stop with ``grace`` seconds of grace.

    The grace, plus everything the agent does around it. When it runs out the
    caller gets ``NodeUnreachable`` (timed out): the stop may have happened,
    may be happening, or may not have started, and it is never read as stopped.
    """
    return (
        float(30 if grace is None else grace)
        + STOP_READ_SECONDS
        + STOP_REMOVE_SECONDS
        + GPU_SETTLE_SECONDS
    )


class NodeOperations:
    """Container operations on exactly one node, over its agent."""

    def __init__(self, hub: AgentHub, node_id: str, *, timeout: float | None = None):
        self.hub = hub
        self.node_id = node_id
        self.timeout = timeout

    def __repr__(self) -> str:  # pragma: no cover — diagnostics only
        return f"<NodeOperations {self.node_id}>"

    async def _lists(self, capability: str) -> bool | None:
        """Whether this node's connected agent says it has ``capability``;
        ``None`` while it has not said anything yet.

        A freshly connected agent has sent no facts, and no facts is not "an
        agent that lists nothing": it is waited for briefly, and when it is still
        not here the answer is unknown, never "update the agent". A node with no
        connection is not judged here: the call itself says so."""
        deadline = time.monotonic() + FACTS_WAIT_SECONDS
        while True:
            connection = self.hub.get(self.node_id)
            if connection is None:
                return True
            facts = connection.facts
            if getattr(connection, "facts_received", True):
                return capability in list(getattr(facts, "capabilities", None) or [])
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.1)

    # ── The one place a result is unwrapped ──────────────────────────────

    async def _call(
        self,
        command: pb.Command,
        expect: str,
        *,
        timeout: float | None = None,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> Any:
        """Send, wait, and turn the payload into a value or an exception.

        ``NodeUnreachable`` propagates untouched from the hub. It is never
        caught here and never converted into a failure — a caller must be able
        to tell "the container is gone" from "we do not know", because
        releasing a GPU on the second one is how two gangs end up fighting
        over one device (§3.3).
        """
        result = await self.hub.call(
            self.node_id,
            command,
            timeout=self.timeout if timeout is None else timeout,
            progress=progress,
        )
        outcome = result.WhichOneof("outcome")
        if outcome == "failure":
            raise NodeOperationError(
                self.node_id, result.failure.type, result.failure.message
            )
        if outcome != expect:
            raise NodeOperationError(
                self.node_id,
                "ProtocolError",
                f"expected a {expect} outcome, got {outcome}",
            )
        return getattr(result, outcome)

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def run_container(
        self,
        image: str,
        name: str,
        env_vars: dict[str, str],
        metadata: ContainerMetadata,
        **kwargs: Any,
    ) -> ContainerInfo:
        """Build and start a container carrying spark-pulse labels.

        Every keyword is optional in the wire sense as well as the Python one:
        one the caller omits is not sent, and the node's ``DockerService``
        applies its own default. A default therefore exists in exactly one
        place in the system.
        """
        command = self.hub.new_command(
            run_container=codec.encode_run_container(
                image, name, env_vars, metadata, **kwargs
            )
        )
        ref = await self._call(command, "container")
        return codec.decode_container_info(ref.container)

    async def ensure_directories(self, paths: Iterable[str]) -> list[str]:
        """Create bind-mount sources on the node. Returns the ones that failed."""
        command = self.hub.new_command(
            ensure_directories=pb.EnsureDirectories(paths=[str(p) for p in paths])
        )
        return list((await self._call(command, "strings")).values)

    async def stop_container(self, name: str, timeout: int | None = None) -> bool:
        message = pb.StopContainer(name=name)
        codec.set_optional(message, "timeout", timeout)
        command = self.hub.new_command(stop_container=message)
        return (
            await self._call(command, "boolean", timeout=stop_deadline(timeout))
        ).value

    async def get_container_status(
        self, name: str, timeout: float = STATUS_PROBE_TIMEOUT
    ) -> dict[str, Any]:
        command = self.hub.new_command(
            get_container_status=pb.GetContainerStatus(name=name)
        )
        return codec.decode_container_status(
            await self._call(command, "status", timeout=timeout)
        )

    async def exec_in_container(
        self,
        container: str,
        command: str | list[str],
        detach: bool | None = None,
        timeout: int | None = None,
        user: str | None = None,
    ) -> ExecResult:
        message = pb.ExecInContainer(
            container=container, command=codec.encode_cmd(command)
        )
        codec.set_optional(message, "detach", detach)
        codec.set_optional(message, "timeout", timeout)
        codec.set_optional(message, "user", user)
        request = self.hub.new_command(exec_in_container=message)
        return codec.decode_exec_result(await self._call(request, "exec"))

    async def get_logs(self, name: str, tail: int | None = None) -> str:
        message = pb.GetLogs(name=name)
        codec.set_optional(message, "tail", tail)
        command = self.hub.new_command(get_logs=message)
        return (await self._call(command, "text")).value

    # ── Copying ──────────────────────────────────────────────────────────

    async def copy_to_container(
        self,
        container: str,
        local_path: str,
        remote_path: str,
        timeout: int | None = None,
    ) -> bool:
        """Copy a file from the control node into a container on this node.

        The file is read here and its bytes travel as payload — there is no
        second hop and no shared filesystem assumed. Its permission bits go
        with it, because the thing most often copied this way is a serve
        script that has to be executable when it lands.

        Bulk artifacts do not come this way. A model or an image is fetched
        once by the control node and distributed through the registry (§3.4);
        this channel carries scripts and configuration.
        """
        source = Path(local_path)
        if source.is_dir():
            return await self.copy_dir_to_container(
                container, local_path, remote_path, timeout
            )
        message = pb.CopyToContainer(
            container=container,
            remote_path=remote_path,
            content=source.read_bytes(),
            source_name=source.name,
        )
        codec.set_optional(message, "mode", os.stat(source).st_mode & 0o7777)
        codec.set_optional(message, "timeout", timeout)
        command = self.hub.new_command(copy_to_container=message)
        return (await self._call(command, "boolean")).value

    async def copy_dir_to_container(
        self,
        container: str,
        local_path: str,
        remote_path: str,
        timeout: int | None = None,
    ) -> bool:
        """Copy a directory tree into a container on this node."""
        source = Path(local_path)
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as raw:
            with tarfile.open(fileobj=raw, mode="w|") as archive:
                for entry in sorted(source.rglob("*")):
                    archive.add(entry, arcname=str(entry.relative_to(source)))
        message = pb.CopyDirToContainer(
            container=container,
            remote_path=remote_path,
            tar_gz=buffer.getvalue(),
            source_name=source.name,
        )
        codec.set_optional(message, "timeout", timeout)
        command = self.hub.new_command(copy_dir_to_container=message)
        return (await self._call(command, "boolean")).value

    # ── Inspection ───────────────────────────────────────────────────────

    async def list_managed_containers(
        self, labels: dict[str, str] | None = None
    ) -> list[ContainerInfo]:
        command = self.hub.new_command(
            list_managed_containers=pb.ListManagedContainers(labels=labels or {})
        )
        listing = await self._call(command, "containers", timeout=LIST_PROBE_TIMEOUT)
        return [codec.decode_container_info(c) for c in listing.containers]

    async def get_container_by_deployment(
        self, deployment: str
    ) -> ContainerInfo | None:
        command = self.hub.new_command(
            get_container_by_deployment=pb.GetContainerByDeployment(
                deployment=deployment
            )
        )
        ref = await self._call(command, "container", timeout=LIST_PROBE_TIMEOUT)
        return codec.decode_container_info(ref.container) if ref.found else None

    async def get_container_by_recipe(self, recipe: str) -> list[ContainerInfo]:
        command = self.hub.new_command(
            get_container_by_recipe=pb.GetContainerByRecipe(recipe=recipe)
        )
        listing = await self._call(command, "containers", timeout=LIST_PROBE_TIMEOUT)
        return [codec.decode_container_info(c) for c in listing.containers]

    # ── Images ───────────────────────────────────────────────────────────

    async def image_exists(self, ref: str) -> bool:
        command = self.hub.new_command(image_exists=pb.ImageExists(ref=ref))
        return (await self._call(command, "boolean", timeout=LIST_PROBE_TIMEOUT)).value

    async def image_info(self, ref: str) -> dict[str, Any] | None:
        command = self.hub.new_command(image_info=pb.ImageInfo(ref=ref))
        found = await self._call(command, "image", timeout=LIST_PROBE_TIMEOUT)
        return codec.decode_image_info(found.image) if found.found else None

    async def list_images(self) -> list[dict[str, Any]]:
        command = self.hub.new_command(list_images=pb.ListImages())
        listing = await self._call(command, "images", timeout=LIST_PROBE_TIMEOUT)
        return [codec.decode_image_info(i) for i in listing.images]

    async def pull_image(
        self,
        ref: str,
        progress: Callable[[dict[str, Any]], None] | None = None,
        interval: float | None = None,
        stall_timeout: float | None = None,
        timeout: float | None = None,
        cancel: Callable[[], bool] | None = None,
        relay: str | None = None,
    ) -> dict[str, Any]:
        """Pull an image onto the node, streaming progress back as it goes.

        ``progress`` is invoked on the control plane's event loop with the same
        dicts ``DockerService`` produces locally, delivered as Progress
        messages on the same stream the command went out on. A progress
        message is never an outcome: the pull is finished when — and only when
        — the result arrives.

        ``cancel`` is polled here and, when it turns true, a Cancel is sent to
        the node — and then we **keep waiting**. That is the whole subtlety:
        the node answers a cancelled pull with a ``PullCancelled`` failure,
        which is a definite outcome, and giving up on the await instead would
        downgrade it to unknown. A caller that cancels a pull knows the pull
        did not happen; it should not have to guess.
        """
        if cancel is not None and cancel():
            # Already withdrawn before anything was sent. Sending it anyway and
            # then chasing it with a Cancel is strictly worse — it starts work
            # on the node that nobody wants, and whether the Cancel wins the
            # race decides what the caller sees. Refusing here is the same
            # outcome, deterministically, with no bytes on the wire.
            raise NodeOperationError(
                self.node_id, "PullCancelled", f"pull of {ref} cancelled"
            )
        message = pb.PullImage(ref=ref, want_progress=progress is not None)
        codec.set_optional(message, "interval", interval)
        codec.set_optional(message, "stall_timeout", stall_timeout)
        codec.set_optional(message, "relay", relay or None)
        command = self.hub.new_command(pull_image=message)
        call = asyncio.ensure_future(
            self._call(command, "pull", timeout=timeout, progress=progress)
        )
        watcher = (
            None
            if cancel is None
            else asyncio.ensure_future(
                self._watch_for_cancel(command.command_id, cancel, interval)
            )
        )
        try:
            outcome = await call
        finally:
            if watcher is not None:
                watcher.cancel()
        return codec.decode_pull_outcome(outcome)

    async def _watch_for_cancel(
        self,
        command_id: str,
        cancel: Callable[[], bool],
        interval: float | None,
    ) -> None:
        """Poll ``cancel`` and send one Cancel to the node when it fires.

        One, not one per tick: the agent records the id and the second message
        would be about a command it has already stopped.
        """
        period = min(interval or CANCEL_POLL_INTERVAL, CANCEL_POLL_INTERVAL)
        while True:
            try:
                fired = bool(cancel())
            except Exception as exc:  # pragma: no cover — a caller's callback
                logger.warning("cancel callback for %s raised: %s", self.node_id, exc)
                return
            if fired:
                self.hub.cancel_command(self.node_id, command_id)
                return
            # Polled *before* sleeping: a caller that cancels before the pull
            # has begun — a teardown racing a deploy — must not have to wait
            # out a poll interval first, and a fast pull must not finish
            # inside one and report success for work the caller withdrew.
            await asyncio.sleep(period)

    async def remove_image(self, ref: str, force: bool | None = None) -> bool:
        message = pb.RemoveImage(ref=ref)
        codec.set_optional(message, "force", force)
        command = self.hub.new_command(remove_image=message)
        return (await self._call(command, "boolean")).value

    # ── Facts and stats ──────────────────────────────────────────────────

    async def get_facts(self) -> pb.NodeFacts:
        """Ask the node to describe itself, now, rather than reading a cache."""
        command = self.hub.new_command(get_facts=pb.GetFacts())
        return await self._call(command, "facts")

    async def get_node_stats(
        self, include: Sequence[str] = (), stall_event_ms: int = 0
    ) -> pb.NodeStats:
        """What the node is doing: utilisation, memory, disks, GPU processes.

        ``include`` names the sections to read (``gpus``, ``memory``,
        ``buddy``, ``disks``, ``load``, ``proc_pressure``, ``stalls``); empty is
        everything but the last two and ``fabric`` (each RoCE port's byte
        counters), which are read only when named. A sampler that wants ``proc_pressure``
        alone makes the agent start no process. ``stalls`` asks the helper's
        eBPF probe for the last minute of reclaim and compaction stalls (#256);
        ``stall_event_ms`` is the length of a single stall that becomes a node
        event (0 keeps the helper's own). ``memory_guard`` asks what the node's
        memory guard is doing.

        The live half of ``get_facts``. Every node answers the same question,
        including the one this process runs on — the monitoring page asks all
        of them the same way.
        """
        command = self.hub.new_command(
            get_node_stats=pb.GetNodeStats(
                include=list(include), stall_event_ms=stall_event_ms
            )
        )
        return await self._call(command, "stats")

    # ── Model snapshots ──────────────────────────────────────────────────

    async def list_snapshot(
        self, repo_path: str, revision: str = "", deep: bool = False
    ) -> pb.SnapshotListing:
        """The files of one snapshot on the node, with sizes.

        Names and sizes, not a verdict. ``hub_cache`` decides what they mean
        here, from the manifest it already holds — the node does not carry a
        second copy of the verifier, which is what shipping ``hub_cache.py``
        over SSH amounted to.
        """
        command = self.hub.new_command(
            list_snapshot=pb.ListSnapshot(
                repo_path=repo_path, revision=revision, deep=deep
            )
        )
        return await self._call(command, "snapshot")

    async def remove_snapshot(
        self, repo_path: str, revision: str = ""
    ) -> pb.SnapshotRemoval:
        """Delete a snapshot, or the whole repository when no revision is given."""
        command = self.hub.new_command(
            remove_snapshot=pb.RemoveSnapshot(repo_path=repo_path, revision=revision)
        )
        return await self._call(command, "removal")

    async def prune_snapshot(
        self,
        repo_path: str,
        revision: str,
        keep_paths: Iterable[str],
        marker_json: str,
    ) -> pb.SnapshotPruning:
        """Cut one revision down to ``keep_paths`` and record ``marker_json``.

        The agent refuses, changing nothing, unless every kept path is in the
        snapshot. It writes the marker first, unlinks the revision's other
        entries, then removes the blobs no revision's snapshot links.
        """
        command = self.hub.new_command(
            prune_snapshot=pb.PruneSnapshot(
                repo_path=repo_path,
                revision=revision,
                keep_paths=[str(path) for path in keep_paths],
                marker_json=marker_json,
            )
        )
        return await self._call(command, "snapshot_pruning")

    async def download_snapshot(
        self,
        repo_path: str,
        model_id: str,
        revision: str,
        files: Sequence[dict[str, Any]],
        *,
        ref: str = "main",
        endpoint: str = "",
        token: str = "",
        trees_json: str = "",
        marker_json: str = "",
        parallel_files: int = 2,
        progress: Callable[[dict[str, Any]], None] | None = None,
        timeout: float | None = None,
        cancel: Callable[[], bool] | None = None,
        peer: dict[str, Any] | None = None,
        force: bool = False,
    ) -> pb.SnapshotTransfer:
        """Download a model snapshot onto the node, from the Hub (#287).

        With ``peer`` (``source_node_id``, ``addresses``, ``port``, ``ticket``)
        the files are read from that node's snapshot listener instead (#313):
        the same plan, the same hashes, the same layout, and no Hub token sent.

        ``files`` is the control plane's plan, already narrowed by
        ``allow_patterns``: ``{path, size, sha256, git_sha1}`` each. The node
        fetches exactly those, refuses a file whose hash is not the manifest's
        and writes the layout the verifier reads. ``token`` goes to this node
        only and is never logged; ``repo_path`` may be ``~/...`` and the answer
        says where the bytes are. ``cancel`` is polled here and a ``Cancel``
        sent to the node when it fires, and then the result is awaited: the
        node answers a cancelled download with ``DownloadCancelled``.
        """
        if cancel is not None and cancel():
            raise NodeOperationError(
                self.node_id, "DownloadCancelled", "the download was cancelled"
            )
        message = pb.DownloadSnapshot(
            repo_path=repo_path,
            model_id=model_id,
            revision=revision,
            ref=ref,
            endpoint=endpoint,
            token=token,
            trees_json=trees_json,
            marker_json=marker_json,
            parallel_files=parallel_files,
            want_progress=progress is not None,
            force=force,
            peer=(
                None
                if peer is None
                else pb.PeerSource(
                    source_node_id=str(peer["source_node_id"]),
                    addresses=[str(a) for a in peer["addresses"]],
                    port=int(peer["port"]),
                    ticket=str(peer["ticket"]),
                )
            ),
            files=[
                pb.SnapshotEntry(
                    path=str(entry["path"]),
                    size_bytes=int(entry.get("size") or 0),
                    sha256=str(entry.get("sha256") or ""),
                    git_sha1=str(entry.get("git_sha1") or ""),
                )
                for entry in files
            ],
        )
        command = self.hub.new_command(download_snapshot=message)
        call = asyncio.ensure_future(
            self._call(
                command,
                "snapshot_transfer",
                timeout=timeout if timeout is not None else DOWNLOAD_TIMEOUT,
                progress=progress,
            )
        )
        watcher = (
            None
            if cancel is None
            else asyncio.ensure_future(
                self._watch_for_cancel(command.command_id, cancel, 1.0)
            )
        )
        try:
            return await call
        finally:
            if watcher is not None:
                watcher.cancel()

    # ── A Mac's runs (#524) and the engines they start (#525) ────────────

    async def run_native(
        self,
        name: str,
        argv: Sequence[str],
        env_vars: dict[str, str],
        metadata: ContainerMetadata,
    ) -> ContainerInfo:
        """Start an installed engine as a launchd job carrying these labels.

        ``argv[0]`` is the path :meth:`get_artifact` answers: the agent starts
        nothing from outside its engines directory.
        """
        command = self.hub.new_command(
            run_native=pb.RunNative(
                name=name,
                argv=[str(arg) for arg in argv],
                env_vars={str(k): str(v) for k, v in env_vars.items()},
                metadata=codec.encode_metadata(metadata),
            )
        )
        ref = await self._call(command, "container")
        return codec.decode_container_info(ref.container)

    async def stop_native(self, name: str) -> bool:
        command = self.hub.new_command(stop_native=pb.StopNative(name=name))
        return (await self._call(command, "boolean", timeout=NATIVE_STOP_TIMEOUT)).value

    async def get_native_status(self, name: str) -> dict[str, Any]:
        command = self.hub.new_command(get_native_status=pb.GetNativeStatus(name=name))
        return codec.decode_container_status(
            await self._call(command, "status", timeout=STATUS_PROBE_TIMEOUT)
        )

    async def get_native_logs(self, name: str, tail: int | None = None) -> str:
        message = pb.GetNativeLogs(name=name)
        codec.set_optional(message, "tail", tail)
        command = self.hub.new_command(get_native_logs=message)
        return (await self._call(command, "text")).value

    async def list_native(
        self, labels: dict[str, str] | None = None
    ) -> list[ContainerInfo]:
        command = self.hub.new_command(list_native=pb.ListNative(labels=labels or {}))
        listing = await self._call(command, "containers", timeout=LIST_PROBE_TIMEOUT)
        return [codec.decode_container_info(c) for c in listing.containers]

    async def get_artifact(self, name: str, sha256: str, entry: str) -> pb.ArtifactRef:
        """Whether an engine archive is on the node, and its program's path."""
        command = self.hub.new_command(
            get_artifact=pb.GetArtifact(name=name, sha256=sha256, entry=entry)
        )
        return await self._call(command, "artifact")

    async def fetch_artifact(
        self,
        name: str,
        url: str,
        sha256: str,
        size_bytes: int,
        entry: str,
        *,
        progress: Callable[[dict[str, Any]], None] | None = None,
        cancel: Callable[[], bool] | None = None,
        timeout: float | None = None,
    ) -> pb.ArtifactRef:
        """Bring an engine archive to the node, unless it is there.

        ``progress`` and ``cancel`` are as for :meth:`download_snapshot`.
        """
        if cancel is not None and cancel():
            raise NodeOperationError(
                self.node_id, "DownloadCancelled", "the download was cancelled"
            )
        command = self.hub.new_command(
            fetch_artifact=pb.FetchArtifact(
                name=name,
                url=url,
                sha256=sha256,
                size_bytes=size_bytes,
                entry=entry,
                want_progress=progress is not None,
            )
        )
        watcher = (
            None
            if cancel is None
            else asyncio.ensure_future(
                self._watch_for_cancel(command.command_id, cancel, 1.0)
            )
        )
        try:
            return await self._call(
                command,
                "artifact",
                timeout=timeout if timeout is not None else DOWNLOAD_TIMEOUT,
                progress=progress,
            )
        finally:
            if watcher is not None:
                watcher.cancel()

    async def serve_snapshot(
        self,
        repo_path: str,
        revision: str,
        bind_addresses: Sequence[str],
        ticket_verifier: bytes,
        ttl_seconds: int,
    ) -> pb.SnapshotServed:
        """Open one listener on the node to serve a snapshot to one peer (#294).

        The first inbound surface an agent opens for a peer, so the node
        refuses an empty or unspecified address list and a ttl over 900.
        ``ticket_verifier`` is the key the control plane minted for this serve.
        """
        command = self.hub.new_command(
            serve_snapshot=pb.ServeSnapshot(
                repo_path=repo_path,
                revision=revision,
                bind_addresses=list(bind_addresses),
                ticket_verifier=bytes(ticket_verifier),
                ttl_seconds=int(ttl_seconds),
            )
        )
        return await self._call(command, "snapshot_served")

    async def stop_serve(self, serve_id: str) -> bool:
        """Close a serve. False when it had already expired or finished."""
        command = self.hub.new_command(stop_serve=pb.StopServe(serve_id=serve_id))
        return (await self._call(command, "boolean")).value

    # ── Caches ───────────────────────────────────────────────────────────

    async def scan_cache(self, paths: Iterable[str]) -> pb.CacheScan:
        """Measure the engine caches on this node.

        The paths travel in their ``~/...`` form and the node expands them
        against its own ``$HOME``: the control plane cannot know a peer's home
        directory, and inventing one would be a guess applied to somebody
        else's filesystem.
        """
        command = self.hub.new_command(
            scan_cache=pb.ScanCache(paths=[str(path) for path in paths])
        )
        return await self._call(command, "cache_scan")

    async def clean_cache(
        self, paths: Iterable[str], include_hub: bool = False
    ) -> pb.CacheClean:
        """Empty the contents of these caches on this node.

        ``include_hub`` is the one thing the caller may unlock: the agent
        refuses ``~/.cache/huggingface/hub`` without it, because that is the
        model cache and the Library's Models section owns removing models.
        """
        command = self.hub.new_command(
            clean_cache=pb.CleanCache(
                paths=[str(path) for path in paths], include_hub=bool(include_hub)
            )
        )
        return await self._call(command, "cache_clean")

    # ── Memory ───────────────────────────────────────────────────────────

    async def compact_memory(
        self,
        drop_caches: bool = True,
        compact: bool = True,
        timeout: float | None = None,
    ) -> pb.MemoryCompaction:
        """Drop the page cache and compact free memory on this node.

        The agent answers with the buddy allocator's free lists before and
        after, and says in ``detail`` why a write did not happen (a missing
        sudo rule included). It does not raise for a refusal: a caller that
        only wants memory in better shape must not have its deploy depend on it.

        ``compact=False`` is a field an older agent does not know: it would read
        the request as "drop and compact", the one thing a caller asking for it
        is avoiding (a co-tenant run is using the node). An agent that does not
        list :data:`CAP_COMPACT_MEMORY_SKIP` is not sent it; the answer says so.
        """
        if not compact:
            lists = await self._lists(CAP_COMPACT_MEMORY_SKIP)
            if lists is None:
                return pb.MemoryCompaction(
                    via="none",
                    detail="this node's agent has not reported what it can do "
                    "yet, so the request to drop caches without compacting was "
                    "not sent; try again",
                )
            if not lists:
                return pb.MemoryCompaction(
                    via="none",
                    detail="this node's agent is older than the request to drop "
                    "caches without compacting; update the agent",
                )
        command = self.hub.new_command(
            compact_memory=pb.CompactMemory(
                drop_caches=bool(drop_caches), skip_compaction=not compact
            )
        )
        return await self._call(command, "memory_compaction", timeout=timeout)

    async def set_memory_guard(
        self, mode: str, loading: list[str] | None = None
    ) -> pb.MemoryGuard:
        """Set the node's memory guard to ``off``, ``warn`` or ``stop``.

        ``loading`` is the deployments on this node that are not yet ready: a
        guard in stop mode stops such a run first. ``None`` says nothing (the
        guard then treats every run as serving, and so does one that was not
        told lately).

        The agent keeps the mode in a file of its own and writes it only when it
        differs, so asking for what it already has is free. An agent older than
        the guard refuses the command, which the caller reads as "no guard".
        """
        command = self.hub.new_command(
            set_memory_guard=pb.SetMemoryGuard(
                mode=mode,
                loading_deployments=loading or [],
                loading_known=loading is not None,
            )
        )
        return await self._call(command, "memory_guard")

    # ── Reachability ─────────────────────────────────────────────────────

    async def probe_outbound(
        self,
        registries: Iterable[str],
        periodic: bool = False,
        hf_endpoints: Iterable[str] | None = None,
        stop: bool = False,
    ) -> pb.OutboundReach:
        """Check now whether this node reaches the Hub and these registries.

        ``periodic`` also repeats it every ten minutes until the session ends;
        ``stop`` ends that and forgets the answer, making no request. No
        credential is ever sent: the agent has none to send.
        """
        command = self.hub.new_command(
            probe_outbound=pb.ProbeOutbound(
                registries=[str(r) for r in registries],
                periodic=bool(periodic),
                hf_endpoints=[str(e) for e in hf_endpoints or ()],
                stop=bool(stop),
            )
        )
        return await self._call(command, "outbound")

    # ── The privileged helper ────────────────────────────────────────────

    async def invoke_helper(
        self, unit: int, request: bytes, timeout: float | None = None
    ) -> pb.HelperAnswer:
        """Relay one encoded ``HelperRequest`` to ``unit``'s socket on this node.

        The agent never reads the request: the caller names the unit (from the
        request's own ``action`` declaration, see ``tools/helper.py``) and the
        helper decides whether to act. An unreachable unit raises
        ``NodeOperationError`` typed ``HelperUnavailable``; a unit that took the
        request and went quiet, ``HelperTimeout`` (the outcome is unknown).
        """
        command = self.hub.new_command(
            invoke_helper=pb.InvokeHelper(unit=unit, request=bytes(request))
        )
        return await self._call(command, "helper_answer", timeout=timeout)

    async def get_helper_status(self) -> pb.HelperStatus:
        """A ``Hello`` to each of the helper's units, each failure classified."""
        command = self.hub.new_command(get_helper_status=pb.GetHelperStatus())
        return await self._call(command, "helper_status")

    async def get_host_events(
        self, after_seq: int = 0, max_events: int = 0, boot_epoch: int = 0
    ) -> pb.HostEvents:
        """Host events after ``after_seq``, oldest first (#254).

        The agent's ring stamps one ``seq`` and one ``boot_epoch`` on every
        event whatever its source. ``boot_epoch`` is the epoch the cursor was
        taken under: a cursor from another epoch is answered from the oldest
        event the ring holds.
        """
        command = self.hub.new_command(
            get_host_events=pb.GetHostEvents(
                after_seq=int(after_seq),
                max=int(max_events),
                boot_epoch=int(boot_epoch),
            )
        )
        return await self._call(command, "host_events")

    async def probe_serve_process(
        self, container: str, patterns: Sequence[str]
    ) -> pb.ServeProcessProbe:
        """Whether a run's serve process is still in ``container``.

        The agent reads the daemon's process table; nothing is executed in the
        container. ``answered`` false means it could not tell.
        """
        command = self.hub.new_command(
            probe_serve_process=pb.ProbeServeProcess(
                container=container, patterns=list(patterns)
            )
        )
        return await self._call(command, "serve_probe", timeout=LIST_PROBE_TIMEOUT)

    # ── Processes ────────────────────────────────────────────────────────

    async def install_bundle(
        self,
        tarball: bytes,
        dir_name: str,
        version: str,
        retry_failed: bool = False,
    ) -> pb.BundleInstalled:
        """Update this node's own agent over the stream, no SSH.

        The agent unpacks ``tarball`` into ``dir_name`` beside the running
        binary, repoints ``current``, replies, then restarts onto it — so this
        call returns just before a brief disconnect and reconnect.
        """
        command = self.hub.new_command(
            install_bundle=pb.InstallBundle(
                tarball=tarball,
                dir_name=dir_name,
                version=version,
                retry_failed=retry_failed,
            )
        )
        return await self._call(command, "bundle_installed")

    async def configure_fabric(
        self,
        interfaces: list[tuple[str, str, str, int]],
        peers: list[tuple[str, str]],
        timeout: float | None = None,
    ) -> pb.FabricResult:
        """Configure this node's ConnectX fabric through its agent.

        ``interfaces`` is ``(netdev, connection_name, cidr, mtu)`` per port;
        ``peers`` is ``(netdev, address)`` to ping once each port is up. The
        agent drives ``nmcli`` under the one sudoers grant it has and reads the
        ports back — no SSH, and nothing written to ``/etc/netplan``.
        """
        command = self.hub.new_command(
            configure_fabric=pb.ConfigureFabric(
                interfaces=[
                    pb.FabricInterface(
                        netdev=netdev,
                        connection_name=name,
                        cidr=cidr,
                        mtu=int(mtu),
                    )
                    for netdev, name, cidr, mtu in interfaces
                ],
                peers=[
                    pb.FabricPeer(netdev=netdev, address=addr) for netdev, addr in peers
                ],
            )
        )
        return await self._call(command, "fabric", timeout=timeout)

    async def diagnose(
        self, request: pb.Diagnose, *, timeout: float | None = None
    ) -> pb.Diagnosis:
        """The doctor's node-local reads, taken by the node's agent (#366).

        The agent reads ``/proc``, ``/sys`` and ``statvfs`` and execs the few
        programs it needs by argv, and answers typed findings: nothing sent here
        is ever run as a command line. An agent older than the operation answers
        "command carries no op", which the caller reads as "update the agent".
        """
        command = self.hub.new_command(diagnose=request)
        return await self._call(command, "diagnosis", timeout=timeout)

    async def check_node(
        self, request: pb.CheckNode, timeout: float | None = None
    ) -> pb.NodeChecks:
        """The node-local checks, read and judged by the agent (#364, #365).

        The pre-flight and the runtime checks ask this instead of sending shell:
        the agent reads ``/proc``, ``/sys``, ``statvfs`` and its own daemon and
        answers with typed findings. An agent older than the operation answers
        "command carries no op", which the caller reads as "update the agent".
        """
        command = self.hub.new_command(check_node=request)
        return await self._call(command, "node_checks", timeout=timeout)

    async def terminate_process(
        self, pid: int, force: bool = False
    ) -> pb.ProcessTermination:
        """Signal one process on the node.

        For the processes the control plane did *not* start. A GPU process
        inside a container it launched is ended by stopping that container;
        this is the stray one holding VRAM that no deployment claims, and it
        is here so that answering "kill it" does not depend on which machine
        the operator happens to be looking at.
        """
        command = self.hub.new_command(
            terminate_process=pb.TerminateProcess(pid=int(pid), force=bool(force))
        )
        return await self._call(command, "termination")
