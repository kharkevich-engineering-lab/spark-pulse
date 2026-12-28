"""Deployment event system for structured lifecycle tracking.

Provides typed events and an SSE-compatible broadcaster for real-time
deployment progress tracking in the frontend.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)


class EventType(str, Enum):
    """Structured deployment event types."""

    # Cluster lifecycle
    CLUSTER_STARTING = "cluster_starting"
    HEAD_CONTAINER_STARTED = "head_container_started"
    WORKER_CONTAINER_STARTED = "worker_container_started"
    RAY_HEAD_READY = "ray_head_ready"
    RAY_WORKER_READY = "ray_worker_ready"
    MOD_APPLIED = "mod_applied"
    LAUNCH_SCRIPT_DEPLOYED = "launch_script_deployed"
    CLUSTER_HEALTHY = "cluster_healthy"
    CLUSTER_START_COMPLETE = "cluster_start_complete"

    CLUSTER_STOPPING = "cluster_stopping"
    CLUSTER_STOP_COMPLETE = "cluster_stop_complete"

    CLUSTER_ROLLBACK_STARTED = "cluster_rollback_started"
    CLUSTER_ROLLBACK_COMPLETED = "cluster_rollback_completed"

    # Deployment lifecycle
    DEPLOYMENT_PLANNED = "deployment_planned"
    DEPLOYMENT_CONTAINER_STARTED = "deployment_container_started"
    DEPLOYMENT_MODS_APPLIED = "deployment_mods_applied"
    DEPLOYMENT_SERVING = "deployment_serving"
    DEPLOYMENT_READY = "deployment_ready"
    DEPLOYMENT_MEMORY_COMPACTED = "deployment_memory_compacted"
    #: Somebody tidied a node's memory by hand (``resource_type: node``).
    NODE_MEMORY_TIDIED = "node_memory_tidied"
    #: The launch gate found less free memory than the run needs and is
    #: waiting (or dropped the caches) before starting the engine.
    DEPLOYMENT_MEMORY_WAIT = "deployment_memory_wait"
    DEPLOYMENT_STARTING = "deployment_starting"
    DEPLOYMENT_STARTED = "deployment_started"
    DEPLOYMENT_STOPPED = "deployment_stopped"
    DEPLOYMENT_ERROR = "deployment_error"
    # Convergence, as opposed to lifecycle. A record whose `sync` changed has
    # not necessarily started or stopped — it has been asked to, and the
    # reconciler is working on it.
    DEPLOYMENT_SYNC = "deployment_sync"
    DEPLOYMENT_DELETED = "deployment_deleted"
    #: Something the host's kernel did to this run's container (#258). One type
    #: per kind, so the event log stores which it was and a reload still says so:
    #: ``host_event`` is the catch-all for a kind this build has no type for.
    HOST_EVENT = "host_event"
    HOST_OOM_KILL = "host_oom_kill"
    HOST_RDMA_FAILURE = "host_rdma_failure"
    #: Reclaim and compaction stalls, one entry per container per minute (count,
    #: longest). The event log evicts these first.
    HOST_STALL = "host_stall"

    #: What the health sweep found on a node changed (#271); a frame per change
    #: only, with ``resource_type: node``.
    NODE_HEALTH = "node_health"

    # Health
    HEALTH_CHECK_FAILED = "health_check_failed"
    HEALTH_CHECK_RECOVERED = "health_check_recovered"

    # Model catalogue
    MODEL_DOWNLOAD_QUEUED = "model.download.queued"
    MODEL_DOWNLOAD_STARTED = "model.download.started"
    MODEL_DOWNLOAD_PROGRESS = "model.download.progress"
    MODEL_DOWNLOAD_COMPLETED = "model.download.completed"
    MODEL_DOWNLOAD_FAILED = "model.download.failed"
    MODEL_DOWNLOAD_CANCELLED = "model.download.cancelled"
    MODEL_DELETED = "model.deleted"

    # Model replication to nodes.  Progress is bytes on the node against bytes
    # the manifest expects, because a spinner over a six-hour transfer tells an
    # operator nothing about whether it is moving.
    MODEL_REPLICATION_STARTED = "model.replication.started"
    MODEL_REPLICATION_PROGRESS = "model.replication.progress"
    MODEL_REPLICATION_VERIFIED = "model.replication.verified"
    MODEL_REPLICATION_FAILED = "model.replication.failed"
    #: The agents' route could not copy a model and SSH took over (#313).
    MODEL_REPLICATION_PULL_FAILED = "model.replication.pull_failed"

    # Narrowing a model to the files a run still reads after its first start
    # (a recipe's ``keep_after_start``): one pair per copy that had files
    # deleted, and ``skipped`` for a copy that was left alone or a narrowing
    # that failed, with the reason. The run it follows is never affected.
    MODEL_NARROW_STARTED = "model.narrow.started"
    MODEL_NARROW_COMPLETED = "model.narrow.completed"
    MODEL_NARROW_SKIPPED = "model.narrow.skipped"

    # Engine image catalogue
    IMAGE_PULL_QUEUED = "image.pull.queued"
    IMAGE_PULL_STARTED = "image.pull.started"
    IMAGE_PULL_PROGRESS = "image.pull.progress"
    IMAGE_PULL_COMPLETED = "image.pull.completed"
    IMAGE_PULL_FAILED = "image.pull.failed"
    IMAGE_PULL_CANCELLED = "image.pull.cancelled"
    IMAGE_DELETED = "image.deleted"
    IMAGE_SYNCED = "image.synced"


#: Event types an operator should read as a failure.
ERROR_EVENTS = frozenset(
    {
        EventType.DEPLOYMENT_ERROR,
        EventType.HEALTH_CHECK_FAILED,
        EventType.CLUSTER_ROLLBACK_STARTED,
        EventType.MODEL_DOWNLOAD_FAILED,
        EventType.MODEL_REPLICATION_FAILED,
        EventType.IMAGE_PULL_FAILED,
    }
)

#: Event types that are neither a failure nor progress: something an operator
#: or a teardown stopped on purpose.
WARNING_EVENTS = frozenset(
    {
        EventType.MODEL_DOWNLOAD_CANCELLED,
        EventType.IMAGE_PULL_CANCELLED,
        EventType.MODEL_REPLICATION_PULL_FAILED,
        EventType.MODEL_NARROW_SKIPPED,
        EventType.DEPLOYMENT_MEMORY_WAIT,
        EventType.HOST_EVENT,
        EventType.HOST_OOM_KILL,
        EventType.HOST_RDMA_FAILURE,
        EventType.HOST_STALL,
    }
)

#: The node event kind each host event type stands for (and back).
HOST_KIND_OF_TYPE: dict[str, str] = {
    EventType.HOST_OOM_KILL.value: "mem.oom_kill",
    EventType.HOST_RDMA_FAILURE.value: "net.rdma_reg_mr_failed",
    EventType.HOST_STALL.value: "mem.reclaim_stall",
}
HOST_TYPE_OF_KIND: dict[str, EventType] = {
    kind: EventType(value) for value, kind in HOST_KIND_OF_TYPE.items()
}


def severity_of(event_type: EventType) -> str:
    """``error``, ``warning`` or ``info`` — what the event stream filters on.

    Derived rather than carried, because every publisher would otherwise have
    to remember to set it and the one that forgot would make an error read as
    routine progress.
    """
    if event_type in ERROR_EVENTS:
        return "error"
    if event_type in WARNING_EVENTS:
        return "warning"
    return "info"


@dataclass(frozen=True, slots=True)
class DeploymentEvent:
    """Structured deployment event.

    ``event_id`` is minted here rather than by whoever renders the event: the
    same event is broadcast over SSE *and* written to the event log, and the
    page that seeds itself from the log and then appends live frames needs the
    two to be recognisably the same thing. Without an id from the source, a
    frame that arrived while the history was in flight appeared twice.
    """

    event_type: EventType
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    resource: str = ""  # cluster name or deployment id
    resource_type: str = ""  # "cluster" or "deployment"
    message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def node(self) -> str:
        """Which node the event is about, when it is about one."""
        return str(self.metadata.get("node") or "")

    @property
    def severity(self) -> str:
        if (
            self.event_type.value in HOST_KIND_OF_TYPE
            or self.event_type is EventType.HOST_EVENT
        ):
            # The node's own reading of the event (#258): 3 and up is an error
            # (an OOM kill, a failed registration), 2 a warning (a stall).
            level = self.metadata.get("severity")
            if isinstance(level, int):
                return "error" if level >= 3 else "warning" if level == 2 else "info"
        return severity_of(self.event_type)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for SSE broadcast."""
        return {
            "event_id": self.event_id,
            "type": self.event_type.value,
            "timestamp": self.timestamp.isoformat(),
            "resource": self.resource,
            "resource_type": self.resource_type,
            "message": self.message,
            "node": self.node,
            "severity": self.severity,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DeploymentEvent:
        """Deserialize from dict."""
        event_id = data.get("event_id")
        return cls(
            event_type=EventType(data["type"]),
            timestamp=datetime.fromisoformat(data["timestamp"]),
            resource=data.get("resource", ""),
            resource_type=data.get("resource_type", ""),
            message=data.get("message", ""),
            metadata=data.get("metadata", {}),
            **({"event_id": event_id} if event_id else {}),
        )


#: How many events one subscriber may have waiting. A browser that has stopped
#: reading (a laptop asleep behind a half-open socket) would otherwise grow its
#: queue for as long as the control plane runs.
SUBSCRIBER_QUEUE_SIZE = 256

#: What a subscriber that fell behind is told instead of the events it lost.
#: Its stream forwards it to the browser, which reads again what the stream
#: would have kept current.
RESYNC_TYPE = "stream.resync"


class EventBroadcaster:
    """Broadcasts deployment events to SSE clients.

    Each subscriber has a bounded queue. When one is full, its backlog is
    dropped and replaced by one ``RESYNC_TYPE`` event: a slow client loses the
    events, and knows it did, rather than holding them in memory or missing
    them silently.
    """

    def __init__(self):
        self._subscribers: list[asyncio.Queue] = []

    async def subscribe(self) -> asyncio.Queue:
        """Subscribe to events. Returns a queue to read from."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE)
        self._subscribers.append(queue)
        return queue

    async def unsubscribe(self, queue: asyncio.Queue) -> None:
        """Unsubscribe from events.

        Takes no lock and awaits nothing: it runs from a ``finally`` while a
        stream is being closed or cancelled, where a wait could be cut short
        and leave the queue registered for good.
        """
        if queue in self._subscribers:
            self._subscribers.remove(queue)

    async def emit(self, event: DeploymentEvent) -> None:
        """Broadcast event to all subscribers."""
        data = event.to_dict()
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                dropped = queue.qsize()
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(
                    {
                        "event_id": uuid.uuid4().hex,
                        "type": RESYNC_TYPE,
                        "timestamp": data["timestamp"],
                        "resource": "",
                        "resource_type": "",
                        "message": "",
                        "node": "",
                        "severity": "warning",
                        "metadata": {"dropped": dropped + 1},
                    }
                )
                logger.warning(
                    "Event subscriber fell behind; dropped %d events", dropped + 1
                )

    async def emit_cluster_event(
        self,
        event_type: EventType,
        cluster_name: str,
        message: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Convenience method for cluster events."""
        await self.emit(
            DeploymentEvent(
                event_type=event_type,
                resource=cluster_name,
                resource_type="cluster",
                message=message,
                metadata=metadata or {},
            )
        )

    async def emit_deployment_event(
        self,
        event_type: EventType,
        deployment_id: str,
        message: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Convenience method for deployment events."""
        await self.emit(
            DeploymentEvent(
                event_type=event_type,
                resource=deployment_id,
                resource_type="deployment",
                message=message,
                metadata=metadata or {},
            )
        )

    @property
    def subscriber_count(self) -> int:
        """Number of active subscribers."""
        return len(self._subscribers)
