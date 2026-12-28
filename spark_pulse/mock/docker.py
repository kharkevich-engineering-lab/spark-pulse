"""Mock Docker SDK client for simulation mode.

Simulates container lifecycle operations without requiring a Docker daemon.
Mirrors the real docker.py API exactly.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Sequence

from docker import errors as _docker_errors

# Import real types so isinstance checks work across mock/real boundary.
# The metadata/exec shapes and the two pull-failure signals are pure types —
# a caller reaching ``tools.docker`` through the switch expects the same
# ``ContainerMetadata``/``ExecResult`` objects and catches the same
# ``PullCancelled``/``PullStalled`` in both modes, so the mock re-exports the
# real ones rather than growing look-alikes the ``except`` clauses would miss.
from spark_pulse.engines.base import APPLE_MODEL
from spark_pulse.tools.docker import (
    AGENT_USER as AGENT_USER,
    ContainerInfo,
    ContainerMetadata as ContainerMetadata,
    DockerService,
    ExecResult as ExecResult,
    PullCancelled as PullCancelled,
    PullStalled as PullStalled,
    prepare_labels as prepare_labels,
    resolve_user as resolve_user,
    split_ref,
)

#: When this process started, so simulated counters have somewhere to count from.
_SIMULATION_STARTED = time.time()

#: The memory guard's mode on each simulated node, as the agent keeps it on its
#: own disk: it survives the control plane asking again without a mode.
_GUARD_MODES: dict[str, str] = {}


#: ``NodeProfile`` attribute -> ``GpuStat`` field, for what the NVML sensor
#: alone reads (#304).
_NVML_PROFILE_FIELDS = (
    ("gpu_graphics_clock_mhz", "graphics_clock_mhz"),
    ("gpu_graphics_clock_max_mhz", "graphics_clock_max_mhz"),
    ("gpu_sm_clock_mhz", "sm_clock_mhz"),
    ("gpu_sm_clock_max_mhz", "sm_clock_max_mhz"),
    ("gpu_video_clock_mhz", "video_clock_mhz"),
    ("gpu_video_clock_max_mhz", "video_clock_max_mhz"),
    ("gpu_mem_clock_mhz", "mem_clock_mhz"),
    ("gpu_mem_clock_max_mhz", "mem_clock_max_mhz"),
    ("gpu_performance_state", "performance_state"),
    ("gpu_ecc_corrected", "ecc_corrected"),
    ("gpu_ecc_uncorrected", "ecc_uncorrected"),
    ("gpu_energy_millijoules", "energy_millijoules"),
    ("gpu_pcie_gen", "pcie_gen"),
    ("gpu_pcie_width", "pcie_width"),
    ("gpu_cuda_driver_version", "cuda_driver_version"),
)


def _held_back(address: str, profile: Any) -> float:
    """How far a clock limit holds the simulated GPU below its maximum."""
    from spark_pulse.mock import helper_sim

    return helper_sim.clock_reduction(address, profile.gpu_graphics_clock_max_mhz)


def _nvml_fields(gpu: Any, profile: Any, address: str = "") -> None:
    """Fill what the profile's sensor measured and leave the rest absent, as
    the agent does for a ``NotSupported`` call: never a zero."""
    if profile.gpu_source != "nvml":
        return
    for attr, name in _NVML_PROFILE_FIELDS:
        value = getattr(profile, attr)
        if value is not None:
            setattr(gpu, name, value)
    # A clock limit the node holds is what the graphics clock reads at
    # the top of a load.
    from spark_pulse.mock import helper_sim

    limit = helper_sim.gpu_clock_limit(address)
    if limit and gpu.HasField("graphics_clock_mhz"):
        gpu.graphics_clock_mhz = min(gpu.graphics_clock_mhz, limit)
    if profile.driver_version:
        gpu.driver_version = profile.driver_version
    if profile.gpu_throttle_reasons is not None:
        # SetInParent keeps an empty list present: measured, none active.
        gpu.throttle_reasons.SetInParent()
        gpu.throttle_reasons.active.extend(profile.gpu_throttle_reasons)


def _psi(line: tuple[float, float, float, int]) -> dict[str, Any]:
    """One profile PSI line as the keyword arguments of a ``PsiLine``."""
    avg10, avg60, avg300, total_us = line
    return {"avg10": avg10, "avg60": avg60, "avg300": avg300, "total_us": total_us}


@dataclass
class MockExecResult:
    """Simulated result of ``Container.exec_run``."""

    exit_code: int = 0
    output: Any = b""


@dataclass
class MockContainer:
    """Simulated Docker container."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = ""
    status: str = "running"
    image: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    executed_commands: list[str] = field(default_factory=list)
    #: ``(command, user)`` per exec. A daemon runs an exec as whoever it was
    #: told to; a simulation that forgets the user cannot catch a deploy that
    #: stops asking for one.
    executed_as: list[tuple[str, str]] = field(default_factory=list)
    log_lines: list[str] = field(default_factory=list)
    #: Whether the process the launch script exec'd is still in here. A
    #: keepalive container outlives the engine inside it — that is the whole
    #: of the failure ``native_runtime.serve_process_alive`` exists to catch —
    #: so a simulation that could not show a live container with a dead serve
    #: process could not show the bug either. Flip it to ``False`` and
    #: ``MockDockerService.probe_serve_process`` answers *no such process*.
    serve_process_running: bool = True
    #: Docker's ``--user``, as resolved by the service before the call.
    user: str | None = None
    _removed: bool = field(default=False, repr=False)
    attrs: dict[str, Any] = field(
        default_factory=lambda: {
            "State": {
                "Status": "running",
                "Running": True,
                "Pid": 0,
                "StartedAt": datetime.now(timezone.utc).isoformat(),
            }
        }
    )

    def logs(self, tail: int | str = "all", **_kwargs: Any) -> bytes:
        """Simulate ``docker logs`` over the recorded lines."""
        lines = self.log_lines
        if isinstance(tail, int):
            lines = lines[-tail:]
        return ("\n".join(lines) + ("\n" if lines else "")).encode()

    def stop(self, timeout: int = 10) -> None:
        """Simulate stopping the container."""
        self.status = "exited"
        self.attrs["State"]["Status"] = "exited"
        self.attrs["State"]["Running"] = False

    def remove(self, force: bool = False) -> None:
        """Simulate removing the container."""
        self._removed = True
        self.status = "removed"

    def exec_run(
        self,
        command: str | list[str],
        demux: bool = False,
        detach: bool = False,
        user: str = "",
        **_kwargs: Any,
    ) -> "MockExecResult":
        """Simulate executing a command inside the container."""
        text = command if isinstance(command, str) else " ".join(command)
        self.executed_commands.append(text)
        self.executed_as.append((text, user))
        self.log_lines.append(f"[mock] exec: {text}")
        output = f"{text.split()[-1] if text else ''}\n".encode()
        return MockExecResult(exit_code=0, output=(output, None) if demux else output)


@dataclass
class MockImage:
    """Simulated Docker image."""

    id: str = field(default_factory=lambda: "sha256:" + uuid.uuid4().hex * 2)
    tags: list[str] = field(default_factory=list)
    attrs: dict[str, Any] = field(default_factory=dict)


# A few engine images the simulated host already has, plus one it has not.
_SEED_IMAGES: list[tuple[str, str, int, str]] = [
    (
        "ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/vllm:0.1.0",
        "sha256:" + "a1" * 32,
        26_843_545_600,
        "2026-08-20T10:00:00Z",
    ),
    (
        "ghcr.io/kharkevich-engineering-lab/spark-pulse-engine/sglang:0.1.0",
        "sha256:" + "b2" * 32,
        22_548_578_304,
        "2026-08-22T09:30:00Z",
    ),
]

# Layer plan used to simulate a pull: (layer id, bytes).
_MOCK_PULL_LAYERS = [
    ("d1a5f0c9", 8_589_934_592),
    ("e2b6a1d0", 10_737_418_240),
    ("f3c7b2e1", 7_516_192_768),
]
_MOCK_PULL_TICK = 0.05

#: What every simulated run on a Mac holds.
MAC_RUN_BYTES = 2 * 1024**3


class MockImagesManager:
    """Simulates ``docker.DockerClient.images``."""

    def __init__(self, seeded: bool = True, daemon: Any = None):
        self.daemon = daemon or _Daemon()
        self._images: dict[str, MockImage] = {}
        if seeded:
            for ref, image_id, size, created in _SEED_IMAGES:
                self.add(ref, image_id=image_id, size=size, created=created)

    def add(
        self,
        ref: str,
        image_id: str | None = None,
        size: int = 1_073_741_824,
        created: str | None = None,
    ) -> MockImage:
        """Register an image as present on the simulated host."""
        repo, tag = split_ref(ref)
        pinned = tag.startswith("sha256:")
        image = MockImage(
            id=image_id or ("sha256:" + uuid.uuid4().hex * 2),
            tags=[] if pinned else [f"{repo}:{tag}"],
        )
        # A digest-pinned pull records *that* digest, not the image's own id.
        # Docker keeps the two apart — ``Id`` is the config digest, a repo
        # digest is the manifest's — and conflating them made simulation kinder
        # than the daemon in the one place distribution depends on: a node that
        # pulled ``repo@sha256:D`` has to be able to say it holds ``sha256:D``,
        # or every seeded image looks like it needs pulling again.
        image.attrs = {
            "Id": image.id,
            "Size": size,
            "Created": created or datetime.now(timezone.utc).isoformat(),
            "RepoTags": list(image.tags),
            "RepoDigests": [f"{repo}@{tag}" if pinned else f"{repo}@{image.id}"],
        }
        self._images[ref] = image
        if not tag.startswith("sha256:"):
            self._images[f"{repo}:{tag}"] = image
        return image

    def get(self, ref: str) -> MockImage:
        self.daemon.check()
        image = self._images.get(ref)
        if image is None:
            raise ImageNotFound(f"No such image: {ref}")
        return image

    def list(self, **_kwargs: Any) -> list[MockImage]:
        self.daemon.check()
        seen: dict[str, MockImage] = {}
        for image in self._images.values():
            seen[image.id] = image
        return list(seen.values())

    def remove(self, ref: str, force: bool = False, **_kwargs: Any) -> None:
        self.daemon.check()
        image = self._images.get(ref)
        if image is None:
            raise ImageNotFound(f"No such image: {ref}")
        for key in [k for k, v in self._images.items() if v is image]:
            del self._images[key]


class MockLowLevelAPI:
    """Simulates ``docker.DockerClient.api`` — only what pulls need."""

    def __init__(self, images: MockImagesManager):
        self._images = images

    def pull(
        self,
        repository: str,
        tag: str = "latest",
        stream: bool = True,
        decode: bool = True,
        **_kwargs: Any,
    ):
        """Yield layer status dicts the way the real streaming pull does."""
        ref = (
            f"{repository}@{tag}"
            if tag.startswith("sha256:")
            else f"{repository}:{tag}"
        )
        yield {"status": f"Pulling from {repository}", "id": tag}
        total = 0
        for layer_id, size in _MOCK_PULL_LAYERS:
            total += size
            for step in (1, 2, 3, 4):
                time.sleep(_MOCK_PULL_TICK)
                yield {
                    "status": "Downloading",
                    "id": layer_id,
                    "progressDetail": {
                        "current": int(size * step / 4),
                        "total": size,
                    },
                }
            yield {
                "status": "Pull complete",
                "id": layer_id,
                "progressDetail": {"current": size, "total": size},
            }
        self._images.add(ref, size=total)
        yield {"status": f"Status: Downloaded newer image for {ref}"}


class DaemonDown(_docker_errors.APIError):
    """What a client raises when the Docker daemon is not answering.

    A real ``docker.errors.APIError``, deliberately: ``DockerService`` catches
    that type by name and turns it into ``unknown``, and the whole point of
    this state is that it reaches *that* branch. A bespoke exception here
    would fall through to the substring fallback instead, which is a different
    code path from the one production takes — and simulation that exercises a
    different branch is worse than none.

    It comes from the *client*, not from the transport, because that is where
    a real daemon refuses. What runs above it is then ``DockerService``'s own
    handling: ``unknown`` from a status, ``False`` from ``image_exists``, a
    raise from a listing.
    """


class _Daemon:
    """Whether this simulated node's Docker is answering. Shared by managers."""

    def __init__(self) -> None:
        self.down = False

    def check(self) -> None:
        if self.down:
            raise DaemonDown(
                "Cannot connect to the Docker daemon at "
                "unix:///var/run/docker.sock. Is the docker daemon running?"
            )


class MockContainersManager:
    """Simulates docker.DockerClient.containers."""

    def __init__(self, daemon: Any = None):
        self.daemon = daemon or _Daemon()
        self._containers: dict[str, MockContainer] = {}

    def run(
        self,
        image: str,
        name: str,
        detach: bool = True,
        environment: dict[str, str] | None = None,
        labels: dict[str, str] | None = None,
        host_config: dict[str, Any] | None = None,
        entrypoint: list[str] | None = None,
        remove: bool = True,
        command: str | list[str] | None = None,
        user: str | None = None,
        **_kwargs: Any,
    ) -> MockContainer:
        """Simulate running a container."""
        self.daemon.check()
        container = MockContainer(
            id=uuid.uuid4().hex[:12],
            name=name,
            status="running",
            image=image,
            labels=labels or {},
            log_lines=[f"[mock] started {name} from {image}"],
            user=user,
        )
        container.attrs["Image"] = image
        self._containers[name] = container
        return container

    def get(self, name: str) -> MockContainer:
        """Get a container by name."""
        self.daemon.check()
        if name not in self._containers:
            raise NotFound(f"Container {name} not found")
        container = self._containers[name]
        if container._removed:
            raise NotFound(f"Container {name} not found")
        return container

    def list(
        self, all: bool = False, filters: dict[str, Any] | None = None
    ) -> list[MockContainer]:
        """List containers with optional label filters."""
        self.daemon.check()
        containers = [c for c in self._containers.values() if not c._removed]
        if not all:
            containers = [c for c in containers if c.status == "running"]

        if filters:
            # Docker's ``label`` filter takes a list (a bare string is also
            # accepted): "key" matches presence, "key=value" matches a value.
            raw = filters.get("label")
            if raw is not None:
                terms = [raw] if isinstance(raw, str) else list(raw)
                for term in terms:
                    if "=" in term:
                        key, value = term.split("=", 1)
                        containers = [
                            c for c in containers if (c.labels or {}).get(key) == value
                        ]
                    else:
                        containers = [c for c in containers if term in (c.labels or {})]

        return containers

    def stop_and_remove(self, name: str) -> bool:
        """Stop and remove a container."""
        if name in self._containers:
            self._containers[name].status = "exited"
            del self._containers[name]
            return True
        return False

    def remove_container(self, name: str) -> bool:
        """Remove a container by name (for stop_container flow)."""
        if name in self._containers:
            del self._containers[name]
            return True
        return False


class MockDockerClient:
    """Simulates docker.DockerClient for testing without Docker daemon."""

    def __init__(self, seeded_images: bool = True):
        self.daemon = _Daemon()
        self.containers = MockContainersManager(daemon=self.daemon)
        self.images = MockImagesManager(seeded=seeded_images, daemon=self.daemon)
        self.api = MockLowLevelAPI(self.images)

    def version(self) -> dict[str, str]:
        """What ``docker.DockerClient.version()`` returns, in the shape callers read.

        The node agent puts this in every ``Hello`` and heartbeat, and the
        doctor reads an *empty* docker version as "the daemon is not answering
        this node". A mock client with no ``version()`` would therefore make
        every simulated node look like it had a dead Docker daemon.
        """
        return {"Version": "29.2.1", "ApiVersion": "1.52"}

    def create_host_config(
        self,
        privileged: bool = False,
        memory: int | None = None,
        memory_swap: int | None = None,
        pids_limit: int | None = None,
        shm_size: str | None = None,
        ulimits: list[Any] | None = None,
        device_requests: list[Any] | None = None,
        cap_add: list[str] | None = None,
        network_mode: str | None = None,
        volumes: dict[str, dict[str, str]] | None = None,
        port_bindings: dict[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Simulate creating a host config (returns dict for mock)."""
        return {
            "privileged": privileged,
            "memory": memory,
            "memory_swap": memory_swap,
            "pids_limit": pids_limit,
            "shm_size": shm_size,
            "ulimits": ulimits,
            "device_requests": device_requests,
            "cap_add": cap_add,
            "network_mode": network_mode,
            "volumes": volumes,
            "port_bindings": port_bindings,
            **extra,
        }


class NotFound(Exception):
    """Simulated docker.errors.NotFound."""


class APIError(Exception):
    """Simulated docker.errors.APIError."""


class ImageNotFound(Exception):
    """Simulated docker.errors.ImageNotFound."""


# ── Mock service ─────────────────────────────────────────────────────────────

_mock_client: MockDockerClient | None = None


def _get_mock_client() -> MockDockerClient:
    """Get or create the mock Docker client."""
    global _mock_client
    if _mock_client is None:
        _mock_client = MockDockerClient()
    return _mock_client


def reset_mock() -> None:
    """Reset the mock state (for testing)."""
    global _mock_client, _service
    _mock_client = MockDockerClient()
    _service = None


def list_mock_containers() -> list[dict[str, Any]]:
    """List all mock containers as dicts."""
    client = _get_mock_client()
    return [
        {
            "id": c.id,
            "name": c.name,
            "status": c.status,
            "image": c.image,
            "labels": c.labels,
        }
        for c in client.containers.list(all=True)
    ]


# ── Mock DockerService ───────────────────────────────────────────────────────

#: The home a simulated node expands `~` against, and what its caches hold.
#:
#: The agent does this expansion for real, against the login user's `$HOME`;
#: the control plane never sees the tilde form come back, so simulation must
#: not either — a page showing `~/.cache/vllm` would be showing a path that
#: exists on no machine.
SIMULATED_HOME = "/home/spark"

#: Plausible sizes for a Spark that has served a few models: bytes and files
#: per `~`-relative cache path.
#: The one cache the Models section owns, `~`-relative — the agent refuses it
#: without ``include_hub``, and so does this.
HUB_CACHE_RELATIVE = ".cache/huggingface/hub"

SIMULATED_CACHES: dict[str, tuple[int, int]] = {
    HUB_CACHE_RELATIVE: (48_542_741_504, 1_284),
    ".cache/vllm": (2_254_857_830, 46),
    ".cache/flashinfer": (933_232_128, 231),
    ".triton": (1_503_238_553, 674),
}


# The real DockerService drives any duck-typed client, so the mock service is
# just the real one wired to MockDockerClient. No monkey-patching: the real
# implementation stays intact for the contract tests.


class MockDockerService(DockerService):
    """DockerService backed by the in-memory MockDockerClient.

    In simulation this also stands in for the *node* service, which is more
    than a container service: an agent answers for its machine's hardware and
    its disk as well. Those three methods are here rather than on a separate
    simulated class because that is where the resolver already points, and a
    second class would only exist to be assembled with this one.
    """

    #: The simulated node's address, which picks its profile (#174). Empty for
    #: a service no node was named for — the environment's default machine.
    address: str = ""

    def __init__(self, client: Any | None = None):
        super().__init__(client or _get_mock_client())
        #: Bind-mount sources a real run would have created here.
        self.ensured: list[str] = []
        self.relayed_pulls: list[tuple[str, str]] = []
        #: Snapshots this simulated node holds: repo path -> revision -> files.
        #: Seeded from the catalogue so a plan that asks the node whether it
        #: holds a model's files gets the answer a downloaded model gives.
        from spark_pulse.mock import models as _models

        self.snapshots: dict[str, dict[str, list[tuple[str, int]]]] = {
            repo: {rev: list(files) for rev, files in revisions.items()}
            for repo, revisions in _models.simulated_snapshots().items()
        }
        #: The completion marker beside each repository, as its agent would
        #: list it: what a filtered download or a replica wrote.
        self.snapshot_markers: dict[str, str] = {}
        #: Bytes of partial files per repository (``blobs/*.incomplete``).
        self.snapshot_in_flight: dict[str, int] = {}
        #: Downloads asked of this node (#287) and serves it holds open (#294).
        self.downloads: list[dict] = []
        self.serves: dict[str, dict] = {}
        #: Processes a caller asked this node to signal.
        self.terminated: list[tuple[int, bool]] = []
        self.fabric_applied: list = []
        #: A Mac's runs (#524), by name, and the engine archives it holds
        #: (#525): ``(name, sha256)`` -> the programs asked for in the archive.
        self.native_runs: dict[str, dict[str, Any]] = {}
        self.artifacts: dict[tuple[str, str], set[str]] = {}
        #: Why this Mac cannot serve the model macOS ships; "" when it can.
        self.apple_model_refusal = ""
        #: One entry per compaction asked of this node (its ``drop_caches``).
        self.compactions: list[bool] = []
        #: Per-unit overrides of the profile's helper state (#249): unit name ->
        #: state, set with :meth:`set_helper_unit`. The two units are
        #: independent, which is the point.
        self.helper_overrides: dict[str, str] = {}
        #: Every request relayed to a helper unit: ``(unit name, action)``.
        self.helper_calls: list[tuple[str, str]] = []
        #: This simulated agent's ring of host events (#254), the real one's
        #: semantics: one ``seq`` and one ``boot_epoch`` whatever the source.
        #: The simulated *helper's* own ring: events put there with
        #: :meth:`emit_host_event`. It is the helper's, so an agent restart
        #: does not empty it, and its epoch changes only when the helper does
        #: (:meth:`restart_helper`).
        self.helper_ring: list[tuple[int, Any]] = []
        self.helper_epoch = int(time.time() * 1000) % 10**9 + 1
        self.helper_last_seq = 0
        #: The agent's ring (the real one's semantics): one ``seq`` and one
        #: ``boot_epoch`` whatever the source, entries ``(seq, event, source,
        #: source_epoch, source_seq)``, fed from the helper's ring by a cursor.
        self.host_ring: list[tuple[int, Any, str, int, int]] = []
        self.host_ring_last_seq = 0
        self.host_ring_capacity = 1000
        self.host_ring_epoch = int(time.time() * 1000)
        self.host_ring_seeded = False
        self.helper_cursor = 0
        self.helper_epoch_seen: int | None = None
        #: The simulated GPU sensor's event ring (#317): ``source: sensor``
        #: events (an Xid with :meth:`emit_xid`), numbered by the sensor and
        #: read by the agent from its own cursor, as the helper's ring is.
        self.sensor_ring: list[tuple[int, Any]] = []
        self.sensor_epoch = int(time.time() * 1000) % 10**9 + 2
        self.sensor_last_seq = 0
        self.sensor_cursor = 0
        self.sensor_epoch_seen: int | None = None
        #: Why the sensor is not watching, set with :meth:`set_sensor_down`;
        #: ``None`` leaves it to the profile.
        self.sensor_down: str | None = None
        #: This node's own caches: ``~``-relative path -> (bytes, files).
        #: One table per simulated machine, because that is the property the
        #: real thing has and the one the page is about — two nodes hold two
        #: sets of caches, and emptying one must not empty the other.
        self.caches: dict[str, tuple[int, int]] = dict(SIMULATED_CACHES)

    # ── Beyond containers: what the agent answers about its machine ──────

    def get_node_stats(
        self, include: Sequence[str] = (), stall_event_ms: int = 0
    ) -> Any:
        """This simulated node's live stats, in the protocol's own shape.

        The numbers are a DGX Spark's: one GB10 reporting ``[N/A]`` for GPU
        memory, which is the case the real one has to keep absent rather than
        turn into a zero.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.mock import profiles

        # Which machine this is (#174): a Spark unless the node's profile says
        # otherwise. A discrete card reports memory of its own.
        profile = profiles.profile_for(self.address)
        if profile.mac is not None:
            return self._mac_stats(profile, include)
        stats = pb.NodeStats(
            cpu_count=profile.cpu_count,
            load_average_1m=1.5,
            cpu_percent=profile.cpu_percent,
            cpu_busiest_core_percent=profile.cpu_busiest_core_percent,
            hottest_sensor_celsius=profile.hottest_sensor_celsius,
            hottest_sensor_name=(
                profile.hottest_sensor_name
                if profile.hottest_sensor_celsius is not None
                else ""
            ),
            memory=pb.MemoryStat(
                total_bytes=profile.memory_total_bytes,
                used_bytes=profile.memory_total_bytes - profile.memory_available_bytes,
                available_bytes=profile.memory_available_bytes,
            ),
        )
        if profile.buddyinfo:
            from spark_pulse.tools import memory_shape

            stats.buddy.page_size_bytes = profile.page_size_bytes
            stats.buddy.free_blocks.extend(
                memory_shape.parse_buddyinfo(profile.buddyinfo)
            )
        stats.gpu_source = profile.gpu_source
        gpu = stats.gpus.add()
        gpu.index = 0
        gpu.name = profile.gpu_name
        gpu.uuid = profile.gpu_uuid
        gpu.utilization_percent = profile.gpu_utilization_percent
        held = _held_back(self.address, profile)
        gpu.temperature_celsius = profile.gpu_temperature_celsius - round(45 * held)
        gpu.power_watts = profile.gpu_power_watts * (1 - 1.35 * held)
        if profile.gpu_power_limit_watts is not None:
            gpu.power_limit_watts = profile.gpu_power_limit_watts
        _nvml_fields(gpu, profile, self.address)
        if profile.gpu_memory_total_bytes is not None:
            used = profile.gpu_memory_used_bytes or 0
            gpu.memory_total_bytes = profile.gpu_memory_total_bytes
            gpu.memory_used_bytes = used
            gpu.memory_free_bytes = profile.gpu_memory_total_bytes - used
        disk = stats.disks.add()
        disk.mount = "/"
        disk.total_bytes = 3_800_000_000_000
        disk.used_bytes = 1_900_000_000_000
        disk.free_bytes = 1_900_000_000_000
        for process in self._simulated_gpu_processes():
            stats.processes.append(process)
        if profile.gpu_memory_total_bytes is None:
            # One pool: what the GPU holds is host memory in use.
            stats.memory.used_bytes = min(
                stats.memory.total_bytes,
                stats.memory.used_bytes
                + sum(p.used_memory_bytes for p in stats.processes),
            )
            stats.memory.available_bytes = max(
                0, stats.memory.available_bytes - self._taken_by_runs()
            )
        if profile.pressure is not None:
            some, full = profile.pressure
            stats.pressure.some.CopyFrom(pb.PsiLine(**_psi(some)))
            stats.pressure.full.CopyFrom(pb.PsiLine(**_psi(full)))
        elif "proc_pressure" in include:
            stats.unavailable.append(
                "pressure: /proc/pressure/memory is unreadable (the kernel may "
                "be booted with psi=0)"
            )
        # Counters that keep moving, as a live kernel's do: the baseline plus
        # a little for every second since the process started.
        elapsed = int(time.time() - _SIMULATION_STARTED)
        for name, value in profile.vm_counters:
            grows = name in ("allocstall_normal", "pgmajfault")
            stats.vm_counters[name] = value + (elapsed * 3 if grows else 0)
        if not include:
            # No mask is the call as it was: no pressure, no counters.
            stats.ClearField("pressure")
            stats.vm_counters.clear()
        else:
            # The agent reads only what is named; the simulator answers in full
            # and drops the rest, which is the same answer.
            if "gpus" not in include:
                stats.ClearField("hottest_sensor_celsius")
                stats.hottest_sensor_name = ""
                del stats.gpus[:]
                del stats.processes[:]
                stats.gpu_source = ""
            if "memory" not in include:
                stats.ClearField("memory")
            if "buddy" not in include:
                stats.ClearField("buddy")
            if "disks" not in include:
                del stats.disks[:]
            if "load" not in include:
                stats.ClearField("cpu_count")
                stats.ClearField("load_average_1m")
                stats.ClearField("cpu_percent")
                stats.ClearField("cpu_busiest_core_percent")
            if "proc_pressure" not in include:
                stats.ClearField("pressure")
                stats.vm_counters.clear()
        if "stalls" in include:
            self._simulated_stalls(stats, profile)
        if "fabric" in include:
            self._simulated_fabric(stats, profile)
        if "memory_guard" in include:
            stats.memory_guard.CopyFrom(self._guard_fact(profile))
        return stats

    def _simulated_fabric(self, stats: Any, profile: Any) -> None:
        """Each port's counters, moving as on a node whose every port is
        cabled, which is what the fabric page draws: a little over 5 Gbit/s of
        RDMA, and next to nothing through the kernel."""
        from spark_pulse.mock import node_checks

        stats.fabric.SetInParent()
        links, _ = node_checks._fabric_messages(node_checks.host_for(profile))
        elapsed = time.time() - _SIMULATION_STARTED
        stats.fabric.uptime_ms = int(elapsed * 1000) + 1
        listed = {hca for hca, _ in profile.rdma_ports}
        for link in links:
            if link.hca not in listed:
                continue
            port = stats.fabric.ports.add(hca=link.hca, netdev=link.netdev, is_up=True)
            port.speed_mbps = 200_000
            carried = int(elapsed * 660_000_000)
            port.rdma_tx_bytes = port.rdma_rx_bytes = carried
            port.net_tx_bytes = port.net_rx_bytes = carried // 100_000

    def _mac_stats(self, profile: Any, include: Sequence[str]) -> Any:
        """A Mac's stats, as ``read_metal`` and ``mac_pressure`` report them:
        no NVML field, no buddy allocator, no PSI."""
        from spark_pulse.agent import agent_pb2 as pb

        def wants(section: str) -> bool:
            return not include or section in include

        mac = profile.mac
        stats = pb.NodeStats()
        if wants("load"):
            stats.cpu_count = profile.cpu_count
            stats.load_average_1m = 1.5
            stats.cpu_percent = profile.cpu_percent
            stats.cpu_busiest_core_percent = profile.cpu_busiest_core_percent
        if wants("memory"):
            stats.memory.total_bytes = profile.memory_total_bytes
            stats.memory.available_bytes = profile.memory_available_bytes
            stats.memory.used_bytes = (
                profile.memory_total_bytes - profile.memory_available_bytes
            )
            stats.mac_pressure.level = mac.pressure_level
            stats.mac_pressure.available_percent = mac.available_percent
            stats.mac_pressure.wired_bytes = mac.wired_bytes
            stats.mac_pressure.compressed_bytes = mac.compressed_bytes
            stats.mac_pressure.swap_used_bytes = mac.swap_used_bytes
        if wants("gpus"):
            stats.gpu_source = profile.gpu_source
            stats.gpus.add(
                name=profile.gpu_name,
                utilization_percent=profile.gpu_utilization_percent,
                memory_used_bytes=mac.gpu_in_use_bytes,
                working_set_bytes=mac.working_set_bytes,
                wired_limit_mb=0,
                power_watts=profile.gpu_power_watts,
            )
            stats.thermal_state = mac.thermal_state
            stats.processes.append(
                pb.GpuProcess(pid=412, name="WindowServer", gpu_percent=2.4)
            )
            for index, (name, run) in enumerate(sorted(self.native_runs.items())):
                if run["state"]["Running"]:
                    stats.processes.add(
                        pid=5000 + index,
                        name=name,
                        used_memory_bytes=MAC_RUN_BYTES,
                        container_id=f"com.sparkpulse.run.{name}",
                    )
        if wants("disks"):
            stats.disks.add(
                mount="/",
                total_bytes=245_000_000_000,
                used_bytes=91_000_000_000,
                free_bytes=154_000_000_000,
            )
        if "proc_pressure" in include:
            stats.unavailable.append("pressure: macOS publishes no PSI")
        if "memory_guard" in include:
            stats.memory_guard.CopyFrom(self._guard_fact(profile))
        return stats

    def _simulated_stalls(self, stats: Any, profile: Any) -> None:
        """The agent's ``stalls`` section (#256): what the helper's reclaim probe
        answered, or ``stalls: <reason>`` when it cannot. Never a zero."""
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.mock import helper_sim

        state = self._helper_state("SERVE")
        if state != "RUNNING":
            stats.unavailable.append(
                f"stalls: the helper's serve unit is {state.lower()}"
            )
            return
        answer = helper_sim.stall_summaries_for(profile)
        if answer.unavailable:
            stats.unavailable.append(f"stalls: {answer.unavailable}")
            return
        for summary in answer.summaries:
            stats.stalls.append(
                pb.StallSummary(
                    container_id=summary.container_id,
                    kind=summary.kind,
                    count=summary.count,
                    total_ns=summary.total_ns,
                    buckets=list(summary.buckets),
                )
            )
        stats.stalls_window_seconds = answer.window_seconds

    def _held_by(self, container: Any) -> int:
        """What a simulated run holds: the fraction of the node it was given
        (a little under it, as an engine's own pool is), else a fixed 83 GiB
        for a run that names none."""
        from spark_pulse.mock import profiles
        from spark_pulse.tools import deployment_records

        default = 83_421 * 1_048_576
        try:
            record = deployment_records.get(
                container.labels.get("spark-pulse.deployment", "")
            )
            fraction = (record or {}).get("gpu_memory_utilization")
            total = profiles.profile_for(self.address).memory_total_bytes
        except Exception:  # noqa: BLE001 - a simulation figure, never a failure
            return default
        if isinstance(fraction, (int, float)) and 0 < fraction <= 1 and total:
            return int(fraction * total * 0.98)
        return default

    def _taken_by_runs(self) -> int:
        """What the runs on this node hold of its one memory pool."""
        return sum(self._held_by(c) for c in self.list_managed_containers())

    def _simulated_gpu_processes(self) -> list[Any]:
        """One GPU process per running managed container, plus one stray.

        The stray is the point. A machine whose every GPU process belongs to a
        deployment is the easy case; the one an operator actually opens this
        page for is the process nothing claims, and simulation that never
        produces one leaves that half of the page untested.
        """
        from spark_pulse.agent import agent_pb2 as pb

        processes = []
        for offset, container in enumerate(self.list_managed_containers()):
            processes.append(
                pb.GpuProcess(
                    pid=90_000 + offset,
                    name="VLLM::EngineCore",
                    used_memory_bytes=self._held_by(container),
                    container_id=container.id[:12],
                )
            )
        processes.append(
            pb.GpuProcess(
                pid=4242,
                name="python3",
                used_memory_bytes=1_024 * 1_048_576,
            )
        )
        return processes

    def compact_memory(
        self,
        drop_caches: bool = True,
        compact: bool = True,
        timeout: float | None = None,
    ) -> Any:
        """Compact this simulated node's free memory.

        ``before`` is the profile's buddyinfo; ``after`` folds every block
        smaller than 2 MiB into the top orders, which is what compaction does
        to a fragmented node and the reading the deploy event reports.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.mock import profiles
        from spark_pulse.tools import memory_shape

        self.compactions.append(bool(drop_caches))
        profile = profiles.profile_for(self.address)
        if profile.mac is not None:
            return self._purge(bool(drop_caches))
        result = pb.MemoryCompaction(
            dropped_caches=bool(drop_caches), compacted=bool(compact)
        )
        # Which path wrote: the helper when its `actions` unit is running, else
        # the sudoers drop-in, else nothing (#259).
        if self._helper_state("ACTIONS") == "RUNNING":
            result.via = "helper"
            self._compact_through_helper(drop_caches, compact)
        elif profile.memory_sudo:
            result.via = "sudo"
        else:
            result.via = "none"
            result.dropped_caches = False
            result.compacted = False
            result.detail = (
                "drop_caches: sudo rule missing; reinstall the agent to add it"
            )
            return result
        if not compact or not profile.buddyinfo:
            return result
        counts = memory_shape.parse_buddyinfo(profile.buddyinfo)
        page = profile.page_size_bytes
        result.before.page_size_bytes = page
        result.before.free_blocks.extend(counts)
        # What compaction leaves is what the node reads from now on: its
        # shape, the pre-flight's finding and the node page all improve.
        import dataclasses

        tidied = memory_shape.fold(profile.buddyinfo, page)
        better = dataclasses.replace(profile, buddyinfo=tidied)
        profiles.use(self.address, better)
        self._fragment_again(profile, better)
        result.after.page_size_bytes = page
        result.after.free_blocks.extend(memory_shape.parse_buddyinfo(tidied))
        if timeout is not None and profile.tidy_seconds > timeout:
            # Written, and the answer came too late: the caller cannot know.
            from spark_pulse.agent.errors import NodeUnreachable, UnreachableReason

            raise NodeUnreachable(
                self.address,
                UnreachableReason.TIMED_OUT,
                f"no answer within {timeout:g}s",
            )
        return result

    def _fragment_again(self, before: Any, better: Any) -> None:
        """Put the node's old shape back after a while, as a build on a real
        node does, unless something else has set the node's profile since."""
        import threading

        from spark_pulse.mock import profiles

        if before.refragment_seconds <= 0:
            return

        def back() -> None:
            if profiles.profile_for(self.address) is better:
                profiles.use(self.address, before)

        timer = threading.Timer(before.refragment_seconds, back)
        timer.daemon = True
        timer.start()

    def _purge(self, drop_caches: bool) -> Any:
        """A Mac's answer: its helper drops the file cache, or nothing does."""
        from spark_pulse.agent import agent_pb2 as pb

        if not drop_caches or self._helper_state("ACTIONS") != "RUNNING":
            return pb.MemoryCompaction(
                via="none",
                detail="only the privileged helper can drop a Mac's file cache, "
                "and it is not running",
            )
        self.helper_calls.append(("ACTIONS", "purge_caches"))
        return pb.MemoryCompaction(dropped_caches=True, via="helper")

    def _compact_through_helper(self, drop_caches: bool, compact: bool) -> None:
        """The request the agent would relay to the `actions` unit, answered by
        the simulated helper so its files and its call log show it."""
        from spark_pulse.agent import helper_pb2
        from spark_pulse.mock import helper_sim, profiles

        request = helper_pb2.HelperRequest(
            id=1,
            write_kernel_knobs=helper_pb2.WriteKernelKnobs(
                drop_caches=3 if drop_caches else 0, compact_memory=bool(compact)
            ),
        )
        self.helper_calls.append(("ACTIONS", "write_kernel_knobs"))
        helper_sim.dispatch(
            helper_pb2.ACTIONS,
            request.SerializeToString(),
            profiles.profile_for(self.address),
            helper_sim.node_for(self.address),
        )

    def emit_host_event(self, kind: str, **fields: Any) -> int:
        """Put an event into the simulated helper's ring, as the helper would,
        or into the GPU sensor's when ``source`` is ``sensor`` (#317).

        Returns the source's own position for it (its source ``seq``).
        ``fields`` are the ``HostEvent`` fields (``source``, ``severity``,
        ``pid``, ``comm``, ``container_id``, ``detail``, ``time_unix_ms``).
        """
        from spark_pulse.agent import helper_pb2

        self._seed_host_ring()
        detail = fields.pop("detail", None) or {}
        event = helper_pb2.HostEvent(
            kind=kind,
            source=fields.pop("source", "helper"),
            time_unix_ms=fields.pop("time_unix_ms", int(time.time() * 1000)),
            **fields,
        )
        for key, value in detail.items():
            event.detail[str(key)] = str(value)
        if event.source == "sensor":
            self.sensor_last_seq += 1
            self.sensor_ring.append((self.sensor_last_seq, event))
            return self.sensor_last_seq
        self.helper_last_seq += 1
        self.helper_ring.append((self.helper_last_seq, event))
        return self.helper_last_seq

    def emit_xid(self, code: int, gpu: int = 0) -> int:
        """An Xid error from the simulated GPU sensor, as its watcher records
        one (#317): ``gpu.xid``, ``source: sensor``, the code in ``detail``."""
        return self.emit_host_event(
            "gpu.xid",
            source="sensor",
            severity=3,
            detail={"xid": str(code), "gpu": str(gpu)},
        )

    def restart_sensor(self) -> None:
        """A sensor restart: its ring is gone and its epoch is a new one."""
        self.sensor_ring = []
        self.sensor_last_seq = 0
        self.sensor_epoch += 1

    def set_sensor_down(self, reason: str | None) -> None:
        """Make the simulated sensor not watching, with ``reason`` (``None``
        gives it back to the profile)."""
        self.sensor_down = reason

    def _sensor_unavailable(self) -> str:
        """Why the sensor is not watching; empty while it is."""
        from spark_pulse.mock import profiles

        if self.sensor_down is not None:
            return self.sensor_down
        profile = profiles.profile_for(self.address)
        if profile.gpu_events_unavailable:
            return profile.gpu_events_unavailable
        if profile.gpu_source != "nvml":
            return "the GPU sensor (spark-pulse-helper) is not beside the agent"
        return ""

    def restart_host_ring(self) -> None:
        """An agent restart: a new epoch and seqs from 1, the agent's ring
        gone. The helper's ring is not the agent's, so it is still there and
        the new agent reads it again from the start."""
        self.host_ring = []
        self.host_ring_last_seq = 0
        self.host_ring_epoch += 1
        self.host_ring_seeded = True
        self.helper_cursor = 0
        self.helper_epoch_seen = None
        self.sensor_cursor = 0
        self.sensor_epoch_seen = None

    def restart_helper(self) -> None:
        """A helper restart: its ring is gone and its epoch is a new one."""
        self.helper_ring = []
        self.helper_last_seq = 0
        self.helper_epoch += 1

    def _seed_host_ring(self) -> None:
        from spark_pulse.mock import profiles

        if self.host_ring_seeded:
            return
        self.host_ring_seeded = True
        for event in profiles.profile_for(self.address).host_events:
            self.emit_host_event(**dict(event))

    def _pump_helper(self) -> None:
        """What the agent does on every ask: read the helper's ring from its
        own cursor and stamp what is new."""
        if self.helper_epoch_seen is not None and (
            self.helper_epoch_seen != self.helper_epoch
        ):
            # The helper restarted: what it held past our cursor is gone, and
            # that is a record in the ring with a seq of its own, as the real
            # agent writes it.
            self._push_host_event(
                self._gap_event("source_restart"),
                "helper:gap",
                self.helper_epoch,
                1,
            )
            self.helper_cursor = 0
        self.helper_epoch_seen = self.helper_epoch
        for seq, event in self.helper_ring:
            if seq <= self.helper_cursor:
                continue
            self._push_host_event(event, "helper", self.helper_epoch, seq)
            self.helper_cursor = seq

    def _pump_sensor(self) -> None:
        """The same for the GPU sensor's ring (#317). A sensor that is not
        watching is not read: its ring is not what the agent would see."""
        if self._sensor_unavailable():
            return
        if self.sensor_epoch_seen is not None and (
            self.sensor_epoch_seen != self.sensor_epoch
        ):
            self._push_host_event(
                self._gap_event("source_restart"),
                "sensor:gap",
                self.sensor_epoch,
                1,
            )
            self.sensor_cursor = 0
        self.sensor_epoch_seen = self.sensor_epoch
        for seq, event in self.sensor_ring:
            if seq <= self.sensor_cursor:
                continue
            self._push_host_event(event, "sensor", self.sensor_epoch, seq)
            self.sensor_cursor = seq

    def _push_host_event(
        self, event: Any, source: str, source_epoch: int, source_seq: int
    ) -> None:
        self.host_ring_last_seq += 1
        self.host_ring.append(
            (self.host_ring_last_seq, event, source, source_epoch, source_seq)
        )
        if len(self.host_ring) > self.host_ring_capacity:
            self.host_ring.pop(0)

    @staticmethod
    def _gap_event(reason: str) -> Any:
        from spark_pulse.agent import helper_pb2

        event = helper_pb2.HostEvent(
            kind="gap", source="agent", time_unix_ms=int(time.time() * 1000)
        )
        event.detail["reason"] = reason
        return event

    def _guard_fact(self, profile: Any) -> Any:
        """What this node's guard says, as the real agent says it: a Mac keeps
        its mode like any node and reports that it cannot watch."""
        from spark_pulse.agent import agent_pb2 as pb

        mode = _GUARD_MODES.get(self.address, "warn")
        if profile.mac is not None:
            return pb.MemoryGuard(
                mode=mode,
                state="unsupported",
                reason="memory pressure is not read on this platform",
            )
        return pb.MemoryGuard(
            mode=mode, state="off" if mode == "off" else "watching", locked=True
        )

    def set_memory_guard(self, mode: str, loading: list[str] | None = None) -> Any:
        """Keep the guard's mode on this simulated node, as the agent does,
        refusing a mode it has not got."""
        from spark_pulse.mock import profiles

        if mode not in ("off", "warn", "stop"):
            raise RuntimeError(f"this agent has no guard mode called '{mode}'")
        _GUARD_MODES[self.address] = mode
        return self._guard_fact(profiles.profile_for(self.address))

    def emit_guard_event(self, kind: str = "mem.guard_warn", **detail: str) -> None:
        """What the memory guard of this simulated node says: an event of the
        agent's own source, with the numbers it carries on a real node."""
        from spark_pulse.agent import helper_pb2

        event = helper_pb2.HostEvent(
            kind=kind,
            source="guard",
            severity=0 if kind == "mem.guard_clear" else 2,
            time_unix_ms=int(time.time() * 1000),
        )
        for key, value in detail.items():
            event.detail[key] = str(value)
        self._push_host_event(event, "guard", 0, 0)

    def get_host_events(
        self, after_seq: int = 0, max_events: int = 0, boot_epoch: int = 0
    ) -> Any:
        """The ring's answer, with the real agent's cursor and gap rules."""
        from spark_pulse.agent import agent_pb2 as pb

        self._seed_host_ring()
        self._pump_helper()
        self._pump_sensor()
        if boot_epoch and boot_epoch != self.host_ring_epoch:
            after_seq = 0
        page = min(max_events or 200, 1000)
        oldest = self.host_ring[0][0] if self.host_ring else None
        dropped = oldest is not None and oldest > after_seq + 1
        picked = [row for row in self.host_ring if row[0] > after_seq][:page]
        next_seq = picked[-1][0] if picked else min(after_seq, self.host_ring_last_seq)
        answer = pb.HostEvents(
            next_seq=next_seq,
            boot_epoch=self.host_ring_epoch,
            gap=dropped,
        )
        down = self._sensor_unavailable()
        answer.sources.add(
            source="sensor",
            state=(
                pb.HostEventSource.NOT_WATCHING if down else pb.HostEventSource.WATCHING
            ),
            reason=down,
        )
        mode = _GUARD_MODES.get(self.address, "warn")
        answer.sources.add(
            source="guard",
            state=(
                pb.HostEventSource.NOT_WATCHING
                if mode == "off"
                else pb.HostEventSource.WATCHING
            ),
            reason="the memory guard is off on this node" if mode == "off" else "",
        )
        for seq, event, source, source_epoch, source_seq in picked:
            answer.events.add(
                seq=seq,
                event=event,
                source=source,
                source_epoch=source_epoch,
                source_seq=source_seq,
            )
        return answer

    def scan_cache(self, paths: Any) -> Any:
        """Measure this simulated node's caches, from its own table.

        Tilde expansion happens here rather than in the caller, because that is
        where it happens on a real node: the agent knows its own ``$HOME`` and
        the control plane does not.
        """
        from spark_pulse.agent import agent_pb2 as pb

        scan = pb.CacheScan()
        for raw in paths or []:
            relative = self._cache_key(str(raw))
            size, files = self.caches.get(relative, (0, 0))
            scan.dirs.append(
                pb.CacheDir(
                    path=f"{SIMULATED_HOME}/{relative}",
                    exists=relative in self.caches,
                    bytes=size,
                    files=files,
                )
            )
        return scan

    def clean_cache(self, paths: Any, include_hub: bool = False) -> Any:
        """Empty this simulated node's caches, and refuse the hub without leave.

        The refusal is simulated because it is real: the agent enforces it, and
        a simulation that always said yes would leave the branch the whole flag
        exists for untested.
        """
        from spark_pulse.agent import agent_pb2 as pb

        cleaned = pb.CacheClean()
        for raw in paths or []:
            relative = self._cache_key(str(raw))
            shown = f"{SIMULATED_HOME}/{relative}"
            if relative == HUB_CACHE_RELATIVE and not include_hub:
                cleaned.results.append(
                    pb.CacheDirResult(
                        path=shown,
                        error=(
                            "refused: the hub cache holds downloaded models, "
                            "which the Models section removes"
                        ),
                    )
                )
                continue
            size, _files = self.caches.get(relative, (0, 0))
            if relative in self.caches:
                self.caches[relative] = (0, 0)
            cleaned.results.append(
                pb.CacheDirResult(path=shown, removed=size > 0, freed_bytes=size)
            )
        return cleaned

    @staticmethod
    def _cache_key(raw: str) -> str:
        """The `~`-relative form of a path, however it was addressed."""
        path = raw.strip()
        for prefix in ("~/", f"{SIMULATED_HOME}/"):
            if path.startswith(prefix):
                return path[len(prefix) :]
        return path.lstrip("/")

    def terminate_process(self, pid: int, force: bool = False) -> Any:
        """Signal a simulated process.

        Nothing here holds a process table, so the answer is decided by the
        pids ``_simulated_gpu_processes`` hands out: one of those is signalled,
        anything else is already gone.
        """
        from spark_pulse.agent import agent_pb2 as pb

        known = {p.pid for p in self._simulated_gpu_processes()}
        if int(pid) in known:
            self.terminated.append((int(pid), bool(force)))
            return pb.ProcessTermination(terminated=True)
        return pb.ProcessTermination(terminated=False, detail="no such process")

    def install_bundle(
        self, tarball: bytes, dir_name: str, version: str, retry_failed: bool = False
    ) -> Any:
        """Accept a self-update on a simulated node and report it staged.

        No real filesystem or restart; the flow is exercised without one. A
        test that wants a failure overrides this.
        """
        from spark_pulse.agent import agent_pb2 as pb

        self.installed_bundle = (dir_name, version, len(tarball))
        return pb.BundleInstalled(
            version=version,
            path=f"/home/spark/.local/share/spark-pulse/agent/{dir_name}",
            restarting=True,
        )

    def configure_fabric(
        self,
        interfaces: list[tuple[str, str, str, int]],
        peers: list[tuple[str, str]],
    ) -> Any:
        """Apply the fabric on a simulated node, as its agent would (#306).

        With the ``actions`` unit RUNNING and offering the action, each port
        goes to the simulated helper, one ``ConfigureFabricPort`` per interface
        with no connection name, and ``via`` is ``helper``; a refusal raises
        and is not retried over sudo. Without one the sudo path stands in: the
        ports are recorded as applied exactly as asked and ``via`` is ``sudo``.
        Either way every peer answers, so the flow is exercised end to end
        without a network. A test that wants a failure overrides this.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import helper_pb2
        from spark_pulse.agent.errors import NodeOperationError
        from spark_pulse.mock import helper_sim, profiles

        steps = [f"configured {len(interfaces)} port(s) via nmcli (simulated)"]
        via = "sudo"
        error = ""
        changed: list[str] = []  # touched: finished, plus the one that failed
        applied = [netdev for netdev, _n, _c, _m in interfaces]
        offered = helper_sim.capabilities_for(
            helper_pb2.ACTIONS, profiles.profile_for(self.address)
        )
        if (
            self._helper_state("ACTIONS") == "RUNNING"
            and "action.configure_fabric_port" in offered
        ):

            def call(netdev: str, cidr: str, mtu: Any, validate_only: bool) -> Any:
                answer = self.invoke_helper(
                    helper_pb2.ACTIONS,
                    helper_pb2.HelperRequest(
                        id=1,
                        configure_fabric_port=helper_pb2.ConfigureFabricPort(
                            netdev=netdev,
                            cidr=cidr,
                            mtu=int(mtu),
                            validate_only=validate_only,
                        ),
                    ).SerializeToString(),
                )
                reply = helper_pb2.HelperReply.FromString(answer.reply)
                if reply.WhichOneof("outcome") == "failure":
                    kind = helper_pb2.FailureKind.Name(reply.failure.kind)
                    # Only INVALID_ARGUMENT is a verdict on the request; every
                    # other kind is the helper being unable (as the agent reads
                    # it), PARTIAL being one that changed something first.
                    raise NodeOperationError(
                        self.address or "simulated",
                        (
                            "HelperRefused"
                            if reply.failure.kind == helper_pb2.INVALID_ARGUMENT
                            else (
                                "HelperPartial"
                                if reply.failure.kind == helper_pb2.PARTIAL
                                else "HelperUnable"
                            )
                        ),
                        f"the helper refused {netdev} ({kind}): {reply.failure.detail}",
                    )
                return reply.fabric_port

            def never_reached(exc: NodeOperationError) -> bool:
                return exc.error_type == "HelperNotDelivered"

            via = "helper"
            try:
                # Every port is checked before any is changed. A check changes
                # nothing, so a helper that is not there is simply not used.
                for netdev, _name, cidr, mtu in interfaces:
                    call(netdev, cidr, mtu, True)
            except NodeOperationError as exc:
                # Only the helper saying no is final: a check changes nothing,
                # so any other failure of it just means it is not used.
                if exc.error_type == "HelperRefused":
                    raise
                via = "sudo"
            if via == "helper":
                steps = []
                applied = []
                for index, (netdev, _name, cidr, mtu) in enumerate(interfaces):
                    try:
                        steps.extend(call(netdev, cidr, mtu, False).steps)
                    except NodeOperationError as exc:
                        if exc.error_type == "HelperRefused" and not changed:
                            raise
                        if (
                            never_reached(exc) or exc.error_type == "HelperUnable"
                        ) and not changed:
                            via = "sudo"
                            steps = [
                                f"configured {len(interfaces)} port(s) via nmcli (simulated)"
                            ]
                            applied = [i[0] for i in interfaces]
                            break
                        # Past validation: this port may be half-configured.
                        unattempted = [i[0] for i in interfaces[index + 1 :]]
                        error = (
                            f"{exc.error_message}; ports changed before it: "
                            f"{', '.join(changed) or 'none'}; not attempted: "
                            f"{', '.join(unattempted) or 'none'}"
                        )
                        # Only a PARTIAL failure or a transport loss after
                        # delivery marks the port; a refusal before any change
                        # (or a connect that failed) does not.
                        if exc.error_type not in (
                            "HelperNotDelivered",
                            "HelperUnable",
                            "HelperRefused",
                        ):
                            error += f"; {netdev} may be half-configured"
                            changed.append(netdev)
                        break
                    changed.append(netdev)
                    applied.append(netdev)
        self.fabric_applied = [i for i in interfaces if i[0] in applied]
        return pb.FabricResult(
            ports=[
                pb.FabricPortState(
                    netdev=netdev,
                    cidr=cidr if netdev in applied else "",
                    address_ok=netdev in applied,
                    mtu=int(mtu) if netdev in applied else 0,
                    mtu_ok=netdev in applied,
                )
                for netdev, _name, cidr, mtu in interfaces
            ],
            pings=[
                pb.FabricPing(netdev=netdev, address=addr, reachable=True)
                for netdev, addr in peers
            ],
            steps=steps,
            via=via,
            error=error,
            changed=changed if error else [],
        )

    # ── The privileged helper (#249) ─────────────────────────────────────

    def set_helper_unit(self, unit: str, state: str) -> None:
        """Set one unit's state (``RUNNING``, ``STOPPED``, ``ABSENT``,
        ``INCOMPATIBLE``, ``REFUSED``, ``UNKNOWN``), leaving the other alone."""
        if unit not in ("SERVE", "ACTIONS", "CACHES"):
            raise ValueError(f"{unit!r} is not a helper unit")
        self.helper_overrides[unit] = state

    def _helper_state(self, unit: str) -> str:
        from spark_pulse.mock import profiles

        if unit in self.helper_overrides:
            return self.helper_overrides[unit]
        return profiles.profile_for(self.address).helper_units.get(unit, "UNKNOWN")

    def _helper_detail(self, unit: str, state: str) -> str:
        from spark_pulse.mock import helper_sim, profiles

        profile = profiles.profile_for(self.address)
        return helper_sim.unit_status(unit, state, profile).detail

    #: How this simulated old agent says it does not know an operation: the
    #: typed ``UnknownOp`` of a current agent, or the ``ValueError`` an agent
    #: from before the type said (same words). A test sets one to hold the
    #: control plane to both.
    unknown_op_type = "ValueError"

    def _no_helper_ops(self) -> Any:
        from spark_pulse.agent.errors import NO_OP_TEXT, NodeOperationError

        return NodeOperationError(
            self.address or "simulated", self.unknown_op_type, NO_OP_TEXT
        )

    def get_helper_status(self) -> Any:
        """Each helper unit as this simulated node's agent would find it.

        A node whose units are both ``UNKNOWN`` is an agent too old for these
        ops, and answers as one does: ``command carries no op``.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import helper_registry
        from spark_pulse.mock import helper_sim, profiles

        profile = profiles.profile_for(self.address)
        # As the real agent: every unit its platform runs, and no other.
        states = {
            unit: self._helper_state(unit)
            for unit in helper_registry.units_on(profile.platform)
        }
        if all(state == "UNKNOWN" for state in states.values()):
            raise self._no_helper_ops()
        return pb.HelperStatus(
            units=[
                helper_sim.unit_status(unit, state, profile)
                for unit, state in states.items()
            ]
        )

    def invoke_helper(
        self, unit: int, request: bytes, timeout: float | None = None
    ) -> Any:
        """Relay an encoded helper request, failing as the real agent does.

        A unit that is not ``RUNNING`` answers ``HelperUnavailable`` with
        ``<state>: <detail>``; both units ``UNKNOWN`` is an agent too old to
        relay at all. Otherwise the simulated helper's handler table answers.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent import helper_pb2
        from spark_pulse.agent.errors import NodeOperationError
        from spark_pulse.mock import helper_sim, profiles

        name = helper_pb2.Unit.Name(unit)
        if name not in ("SERVE", "ACTIONS", "CACHES"):
            raise NodeOperationError(
                self.address or "simulated",
                "ValueError",
                "invoke_helper names no unit: it is SERVE, ACTIONS or CACHES",
            )
        states = {u: self._helper_state(u) for u in ("SERVE", "ACTIONS", "CACHES")}
        if all(state == "UNKNOWN" for state in states.values()):
            raise self._no_helper_ops()
        state = states[name]
        if state != "RUNNING":
            raise NodeOperationError(
                self.address or "simulated",
                # A refusing unit hangs up on a connection that was made; every
                # other state is a connect that failed.
                "HelperUnavailable" if state == "REFUSED" else "HelperNotDelivered",
                (
                    f"{state}: {detail}"
                    if (detail := self._helper_detail(name, state))
                    else state
                ),
            )
        decoded = helper_pb2.HelperRequest.FromString(request)
        self.helper_calls.append((name, decoded.WhichOneof("action") or ""))
        reply = helper_sim.dispatch(
            unit,
            request,
            profiles.profile_for(self.address),
            helper_sim.node_for(self.address),
            address=self.address,
        )
        return pb.HelperAnswer(reply=reply)

    def probe_outbound(
        self,
        registries: Any,
        periodic: bool = False,
        hf_endpoints: Any = None,
        stop: bool = False,
    ) -> Any:
        """What this simulated node's profile says it can reach (#295).

        A profile is online unless it says otherwise; a stop answers nothing.
        """
        import time

        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.mock import profiles

        self.outbound_probes = getattr(self, "outbound_probes", [])
        self.outbound_probes.append(
            {
                "registries": list(registries or []),
                "periodic": bool(periodic),
                "hf_endpoints": list(hf_endpoints or []),
                "stop": bool(stop),
            }
        )
        if stop:
            return pb.OutboundReach()
        profile = profiles.profile_for(self.address)
        state = "reachable" if profile.online else "unreachable"
        return pb.OutboundReach(
            huggingface=state,
            hubs=[
                pb.RegistryReach(host=str(e), state=state)
                for e in hf_endpoints or ["https://huggingface.co"]
            ],
            registries=[
                pb.RegistryReach(host=str(host), state=state)
                for host in registries or []
            ],
            checked_unix=int(time.time()),
        )

    def probe_serve_process(self, container: str, patterns: Any) -> Any:
        """The simulated container's serve process, as the agent would say.

        ``serve_process_running`` is the switch: flip it off and the probe
        answers *no such process* while the container stays up, which is the
        failure it exists to catch. A container this node does not hold is
        an unanswered question, never a death.
        """
        from spark_pulse.agent import agent_pb2 as pb

        found = self.client.containers._containers.get(str(container))
        if found is None or not [p for p in patterns or [] if p]:
            return pb.ServeProcessProbe(answered=False, detail="cannot tell")
        return pb.ServeProcessProbe(
            answered=True, alive=bool(found.serve_process_running)
        )

    def diagnose(self, request: Any) -> Any:
        """The doctor's node-local reads on a simulated node.

        Answered from a simulated machine built from the node's hardware
        profile (:func:`spark_pulse.mock.node_diagnosis.simulated_node`), as its
        agent would answer, so the health sweep over a dev server shows real
        findings. A node a test installs an agent on answers through its own
        :class:`~spark_pulse.mock.bootstrap_node.SimulatedNode` instead.
        """
        from spark_pulse.mock import node_diagnosis

        self.diagnoses = getattr(self, "diagnoses", [])
        self.diagnoses.append(request)
        # Answered from the node's profile, as its agent would, so a dev server
        # and the health sweep show what a machine of that hardware reports.
        return node_diagnosis.answer_for_address(request, self.address)

    def check_node(self, request: Any, timeout: float | None = None) -> Any:
        """The node-local checks of a simulated node, judged as its agent would.

        The simulated host is the node's profile (a Spark unless a test chose
        another): :mod:`spark_pulse.mock.node_checks` reads it and judges it
        with the reasons and readings the agent's own checks use.
        """
        from spark_pulse.agent import checks as node_checks
        from spark_pulse.mock import node_checks as simulated
        from spark_pulse.mock import profiles

        profile = profiles.profile_for(self.address)
        host = simulated.host_for(profile)
        if profile.gpu_memory_total_bytes is None and host.mem_available_bytes:
            # One pool: what the runs here hold is not free, as the node's
            # own figures say (``_simulated_gpu_processes``).
            host.mem_available_bytes = max(
                0, host.mem_available_bytes - self._taken_by_runs()
            )
        return simulated.answer(node_checks.CheckRequest.from_pb(request), host).to_pb()

    def list_snapshot(
        self, repo_path: str, revision: str = "", deep: bool = False
    ) -> Any:
        """What this simulated node holds for one model snapshot."""
        from spark_pulse.agent import agent_pb2 as pb

        revisions = self.snapshots.get(self._expand(repo_path)) or {}
        resolved = revision or next(iter(revisions), "")
        files = revisions.get(resolved)
        listing = pb.SnapshotListing(
            revision=resolved,
            present=files is not None,
            marker_json=self.snapshot_markers.get(self._expand(repo_path), ""),
            # A current agent always says; a test primes it to look like a
            # download in flight, or deletes it to look like an old agent.
            incomplete_bytes=self.snapshot_in_flight.get(self._expand(repo_path), 0),
        )
        for name, size in files or []:
            entry = listing.files.add()
            entry.path = name
            entry.size_bytes = size
            entry.is_symlink = True
            entry.resolved = True
            if deep:
                entry.sha256 = f"sha256-of-{name}"
            listing.bytes_present += size
        return listing

    @staticmethod
    def _expand(repo_path: str) -> str:
        """``~/…`` against this simulated node's home, as its agent would."""
        from pathlib import Path

        if repo_path.startswith("~"):
            return str(Path.home() / repo_path[1:].lstrip("/"))
        return repo_path

    def download_snapshot(
        self,
        repo_path: str,
        model_id: str,
        revision: str,
        files: Any,
        **kwargs: Any,
    ) -> Any:
        """Land a snapshot on this simulated node, as its agent would.

        Every file is refused unless it is a plain relative path inside the
        repository — the same rule the agent holds, and the reason a simulated
        node can never hold a link that leaves its repository directory — and
        carries a hash. Progress is reported file by file, and a cancel is read
        between them.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.errors import NodeOperationError

        repo = self._expand(repo_path)
        plan = list(files)
        for entry in plan:
            path = str(entry["path"])
            parts = path.split("/")
            if not path or any(p in ("", ".", "..") for p in parts):
                raise NodeOperationError(
                    "simulated",
                    "ValueError",
                    f"{path!r} is not a path inside the repository",
                )
            if not (entry.get("sha256") or entry.get("git_sha1")):
                raise NodeOperationError(
                    "simulated", "ValueError", f"{path} carries no hash"
                )
        total = sum(int(e.get("size") or 0) for e in plan)
        progress = kwargs.get("progress")
        cancel = kwargs.get("cancel")
        peer = kwargs.get("peer")
        if peer is not None:
            # A simulated pull: the source must be serving this revision to this
            # node's ticket, as the real listener would insist. The peer's
            # addresses are tried in order and the first is the one used.
            if not peer.get("addresses"):
                raise NodeOperationError(
                    "simulated",
                    "RuntimeError",
                    "no address of the source node accepted a connection: "
                    "none was listed",
                )
        landed: list[tuple[str, int]] = []
        done = 0
        for index, entry in enumerate(plan, start=1):
            if cancel is not None and cancel():
                raise NodeOperationError(
                    "simulated", "DownloadCancelled", "the download was cancelled"
                )
            size = int(entry.get("size") or 0)
            landed.append((str(entry["path"]), size))
            done += size
            if progress is not None:
                progress(
                    {
                        "current_file": str(entry["path"]),
                        "files_done": index,
                        "files_total": len(plan),
                        "bytes_done": done,
                        "bytes_total": total,
                    }
                )
        self.snapshots.setdefault(repo, {})[revision] = landed
        marker = kwargs.get("marker_json")
        if marker:
            self.snapshot_markers[repo] = str(marker)
        self.downloads.append(
            {
                "repo_path": repo_path,
                "model_id": model_id,
                "revision": revision,
                "files": [p for p, _ in landed],
                "token_sent": bool(kwargs.get("token")),
                "marker": bool(kwargs.get("marker_json")),
                "peer": dict(peer) if peer is not None else None,
            }
        )
        return pb.SnapshotTransfer(
            files_done=len(landed),
            bytes_done=done,
            repo_path=repo,
            snapshot_path=f"{repo}/snapshots/{revision}",
            address_used=str(peer["addresses"][0]) if peer is not None else "",
        )

    def _mac_only(self) -> None:
        """Refuse a Mac's operation on a node that is not one, as its agent does."""
        from spark_pulse.agent.errors import NodeOperationError
        from spark_pulse.mock import profiles

        if profiles.profile_for(self.address).mac is None:
            raise NodeOperationError(
                self.address or "simulated",
                "Unsupported",
                "running an engine outside a container needs macOS",
            )

    def _refuse_native(self, kind: str, why: str) -> Any:
        from spark_pulse.agent.errors import NodeOperationError

        return NodeOperationError(self.address or "simulated", kind, why)

    def run_native(
        self, name: str, argv: Any, env_vars: Any, metadata: Any
    ) -> ContainerInfo:
        """Start an engine this node holds; anything else is refused."""
        self._mac_only()
        argv = [str(arg) for arg in argv]
        installed = {APPLE_MODEL} | {
            self._program(key, entry)
            for key, entries in self.artifacts.items()
            for entry in entries
        }
        if not argv or argv[0] not in installed:
            raise self._refuse_native(
                "ValueError", "the program is not an installed engine"
            )
        if name in self.native_runs:
            raise self._refuse_native(
                "RuntimeError", f"a run named {name} is already on this node"
            )
        self.native_runs[name] = {
            "argv": argv,
            "env": dict(env_vars or {}),
            "labels": prepare_labels(metadata, name, metadata.image),
            "metadata": metadata,
            "state": {"Status": "running", "Running": True},
            "log": f"{argv[0]} started\n",
        }
        return self._native_info(name)

    def _native_info(self, name: str) -> ContainerInfo:
        run = self.native_runs[name]
        return ContainerInfo(
            id=f"com.sparkpulse.run.{name}",
            name=name,
            status=run["state"]["Status"],
            image=run["metadata"].image,
            metadata=run["metadata"],
            labels=dict(run["labels"]),
        )

    def end_native(self, name: str, signal: int | None = None, code: int = 0) -> None:
        """Test hook: the engine ends by itself, as launchd would report it."""
        state: dict[str, Any] = {"Status": "exited", "Running": False}
        state["ExitCode"] = code if signal is None else 128 + signal
        if signal is not None:
            state["Signal"] = signal
        self.native_runs[name]["state"] = state

    def stop_native(self, name: str) -> bool:
        self._mac_only()
        return self.native_runs.pop(name, None) is not None

    def get_native_status(self, name: str) -> dict[str, Any]:
        self._mac_only()
        run = self.native_runs.get(name)
        if run is None:
            return {
                "status": "missing",
                "running": False,
                "id": None,
                "state": {},
                "error": f"Run '{name}' not found",
            }
        return {
            "status": run["state"]["Status"],
            "running": run["state"]["Running"],
            "id": f"com.sparkpulse.run.{name}",
            "state": dict(run["state"]),
            "error": None,
        }

    def get_native_logs(self, name: str, tail: int = 200) -> str:
        self._mac_only()
        run = self.native_runs.get(name)
        if run is None:
            return f"Run '{name}' not found"
        lines = run["log"].splitlines(keepends=True)
        return "".join(
            lines if tail < 0 else lines[len(lines) - min(tail, len(lines)) :]
        )

    def list_native(self, labels: dict[str, str] | None = None) -> list[ContainerInfo]:
        """The runs carrying these labels; an empty value asks for the key alone."""
        self._mac_only()

        def carries(held: dict[str, str]) -> bool:
            return all(
                held.get(key) == value if value else key in held
                for key, value in (labels or {}).items()
            )

        return [
            self._native_info(name)
            for name, run in sorted(self.native_runs.items())
            if carries(run["labels"])
        ]

    @staticmethod
    def _program(key: tuple[str, str], entry: str) -> str:
        name, sha256 = key
        engines = "/Users/spark/Library/Caches/spark-pulse/engines"
        return f"{engines}/{name}/{sha256}/{entry}"

    def get_artifact(self, name: str, sha256: str, entry: str) -> Any:
        from spark_pulse.agent import agent_pb2 as pb

        self._mac_only()
        if name == APPLE_MODEL:
            why = self.apple_model_refusal
            return pb.ArtifactRef(
                present=not why, path="" if why else APPLE_MODEL, reason=why
            )
        if entry not in self.artifacts.get((name, sha256), ()):
            return pb.ArtifactRef()
        return pb.ArtifactRef(present=True, path=self._program((name, sha256), entry))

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
        """Land an engine archive, with the refusals that need no bytes."""
        self._mac_only()
        if not url.startswith("https://"):
            raise self._refuse_native("ValueError", "an engine is fetched over https")
        if size_bytes <= 0:
            raise self._refuse_native("ValueError", "the artifact's size is not given")
        if cancel is not None and cancel():
            raise self._refuse_native("DownloadCancelled", "the download was cancelled")
        if (name, sha256) not in self.artifacts and progress is not None:
            progress(
                {
                    "current_file": name,
                    "files_done": 1,
                    "files_total": 1,
                    "bytes_done": size_bytes,
                    "bytes_total": size_bytes,
                }
            )
        self.artifacts.setdefault((name, sha256), set()).add(entry)
        return self.get_artifact(name, sha256, entry)

    def serve_snapshot(
        self,
        repo_path: str,
        revision: str,
        bind_addresses: Any,
        ticket_verifier: bytes,
        ttl_seconds: int,
    ) -> Any:
        """Open a simulated serve, refusing what the agent refuses."""
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.errors import NodeOperationError

        addresses = [str(a) for a in bind_addresses]
        if not addresses or any(a in ("0.0.0.0", "::", "") for a in addresses):
            raise NodeOperationError(
                "simulated",
                "ValueError",
                "bind_addresses must name interfaces, never every interface",
            )
        if not 1 <= int(ttl_seconds) <= 900:
            raise NodeOperationError(
                "simulated", "ValueError", "ttl_seconds must be between 1 and 900"
            )
        if revision not in (self.snapshots.get(self._expand(repo_path)) or {}):
            raise NodeOperationError(
                "simulated",
                "FileNotFoundError",
                "that snapshot is not on this node, so there is nothing to serve",
            )
        import time

        serve_id = f"serve-{len(self.serves) + 1}"
        port = 40000 + len(self.serves) + 1
        expires = int(time.time()) + int(ttl_seconds)
        self.serves[serve_id] = {
            "repo_path": repo_path,
            "revision": revision,
            "addresses": addresses,
            "port": port,
        }
        return pb.SnapshotServed(
            serve_id=serve_id, port=port, expires_unix=expires, addresses=addresses
        )

    def stop_serve(self, serve_id: str) -> bool:
        """Close a simulated serve. False when there was none."""
        return self.serves.pop(serve_id, None) is not None

    def remove_snapshot(self, repo_path: str, revision: str = "") -> Any:
        """Delete one revision, or the whole repository."""
        from spark_pulse.agent import agent_pb2 as pb

        repo_path = self._expand(repo_path)
        revisions = self.snapshots.get(repo_path)
        if not revisions:
            return pb.SnapshotRemoval(removed=False)
        if revision:
            files = revisions.pop(revision, None)
            if files is None:
                return pb.SnapshotRemoval(removed=False)
            freed = sum(size for _name, size in files)
            paths = [f"{repo_path}/snapshots/{revision}"]
        else:
            freed = sum(size for files in revisions.values() for _name, size in files)
            paths = [repo_path]
            self.snapshots.pop(repo_path, None)
            self.snapshot_markers.pop(repo_path, None)
        return pb.SnapshotRemoval(removed=True, freed_bytes=freed, paths=paths)

    def prune_snapshot(
        self, repo_path: str, revision: str, keep_paths: Any, marker_json: str
    ) -> Any:
        """Cut one revision down to the files named, as the agent would.

        The same refusals, with nothing changed: no such revision, nothing to
        keep, no marker, or a kept path the snapshot does not hold.
        """
        from spark_pulse.agent import agent_pb2 as pb
        from spark_pulse.agent.errors import NodeOperationError

        def _refuse(why: str) -> NodeOperationError:
            return NodeOperationError(self.address or "local", "ValueError", why)

        repo_path = self._expand(repo_path)
        keep = [str(path) for path in keep_paths or []]
        files = (self.snapshots.get(repo_path) or {}).get(revision)
        if files is None:
            raise _refuse(f"there is no snapshot of revision {revision}")
        if not keep:
            raise _refuse("keep_paths is empty: that would delete the whole revision")
        if not str(marker_json or "").strip():
            raise _refuse("marker_json is required")
        held = {name for name, _size in files}
        for path in keep:
            if path not in held:
                raise _refuse(
                    f"{path} is to be kept and is not in the snapshot; "
                    "nothing was removed"
                )
        self.snapshot_markers[repo_path] = str(marker_json)
        going = [(name, size) for name, size in files if name not in keep]
        self.snapshots[repo_path][revision] = [
            (name, size) for name, size in files if name in keep
        ]
        return pb.SnapshotPruning(
            files_removed=len(going),
            blobs_removed=len(going),
            freed_bytes=sum(size for _name, size in going),
            files_kept=len(keep),
        )

    def copy_to_container(
        self,
        container: str,
        local_path: str,
        remote_path: str,
        timeout: int = 120,
    ) -> bool:
        """Pretend the file was copied into the container."""
        return True

    def ensure_directories(self, paths: Any) -> list[str]:
        """Record the directories a real run would create, and create none.

        Simulation must not reach into a developer's home directory, so the
        paths are remembered for tests to assert on instead.

        Stripped, because the real implementations strip: ``os.makedirs`` is
        given ``str(raw).strip()`` and the SSH path quotes the stripped path,
        so remembering the padded one would have made simulation the only
        place where a trailing newline stayed part of a directory name.
        """
        self.ensured.extend(
            str(path).strip() for path in (paths or []) if str(path).strip()
        )
        return []

    def pull_image(
        self,
        ref: str,
        progress: Any | None = None,
        interval: float = 0.0,
        cancel: Any | None = None,
        stall_timeout: float | None = None,
        relay: str | None = None,
    ) -> dict[str, Any]:
        """Pull through the real aggregation code over the simulated stream.

        The interval defaults to 0 so the handful of simulated ticks all reach
        the caller instead of being throttled into a single event. The stall
        watchdog is kept on, driven by the same config value as production, so
        simulation exercises the watched path rather than a shortcut around it.
        """
        if relay:
            # What the node would have been asked to open, kept for the tests
            # that assert a peer is pulled through its relay.
            self.relayed_pulls.append((ref, relay))
        return super().pull_image(
            ref,
            progress,
            interval=interval,
            cancel=cancel,
            stall_timeout=stall_timeout,
        )


# ── The shared simulated service ─────────────────────────────────────────────

_service: MockDockerService | None = None


def _get_service() -> MockDockerService:
    """Get the global mock DockerService instance."""
    global _service
    if _service is None:
        _service = MockDockerService()
    return _service
