"""Engine abstraction — spec model, launch script container and base class.

An *engine* is a serving framework (vLLM, SGLang). Everything framework
specific lives here or in the concrete engine module; the runtime and cluster
code stay engine agnostic.

The declarative half of an engine comes from an ``engine.yaml`` published by
the ``spark-pulse-engine`` repo (see ``spark-engine.schema.json``); it is parsed
into :class:`EngineSpec`. The Python subclass only holds rendering logic.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import socket
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

logger = logging.getLogger(__name__)

#: The largest topology any engine may be asked for.
#:
#: NVIDIA's Sync cluster assistant supports "two to a maximum of four DGX Spark
#: devices" (https://docs.nvidia.com/sync/latest/cluster-assistant.html), and
#: its own playbooks cover exactly three arrangements: two nodes on one cable,
#: three in a switchless ring, and four behind a QSFP switch. A fifth node has
#: no NVIDIA-documented configuration and no way for us to check one, so the
#: plan refuses it by number rather than letting an operator discover it as a
#: rendezvous that never forms. Larger clusters do exist in the community —
#: an eight-node build behind two MikroTik CRS812-DDQ switches is described at
#: https://forums.developer.nvidia.com/t/6x-spark-setup/354399 — but nothing
#: authoritative describes how to configure one, so we do not pretend to.
MAX_CLUSTER_NODES = 4

#: Engines that take ``engines.<name>.stages``: a server built of stages, each
#: with its own memory fraction and settings, which it reads from
#: ``--stage-overrides``. vLLM-Omni's speech and music deploys are two stages
#: at 0.3 of the device each by default (about 72 GB for a 1.7B voice model on
#: a GB10), so a recipe has to be able to say less.
STAGE_ENGINES = frozenset({"vllm-omni"})

# ── Spec model (mirrors engine.yaml) ─────────────────────────────────────────


class EnginePorts(BaseModel):
    model_config = ConfigDict(extra="allow")

    api: int = 8000
    rendezvous: int | None = None
    #: The port a *worker* rank listens on when an engine spans nodes by
    #: having its workers serve rather than by forming a rendezvous. Only
    #: llama.cpp's RPC backend does that; see
    #: :mod:`spark_pulse.engines.llama_cpp`.
    rpc: int | None = None


class EngineContainer(BaseModel):
    """Resource profile for the container that runs this engine."""

    model_config = ConfigDict(extra="allow")

    privileged: bool = False
    ipc_host: bool = False
    network_host: bool = False
    shm_size_gb: int | None = None
    devices: list[str] = Field(default_factory=list)
    cap_add: list[str] = Field(default_factory=list)
    ulimits: dict[str, str] = Field(default_factory=dict)
    keepalive: str = "sleep infinity"


class EngineMultiNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    style: str = "none"
    extra_args: list[str] = Field(default_factory=list)


class EngineRuntime(BaseModel):
    model_config = ConfigDict(extra="allow")

    python: str | None = None
    workdir: str | None = None
    site_packages: str | None = None
    serve: str = ""
    model_arg: str = "positional"
    readiness: str = "/health"
    models_endpoint: str | None = None
    metrics: str | None = None
    ports: EnginePorts = Field(default_factory=EnginePorts)
    cache_mounts: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    container: EngineContainer = Field(default_factory=EngineContainer)
    multi_node: EngineMultiNode = Field(default_factory=EngineMultiNode)
    param_flags: dict[str, str] = Field(default_factory=dict)
    #: Fixed arguments the spec-driven renderer puts after the model and the
    #: mapped params, before the recipe's own. For a server that wants its
    #: model first, so a flag every launch needs cannot ride in ``serve``:
    #: ``vllm serve <model> --omni``. Empty for every spec written before it.
    extra_args: list[str] = Field(default_factory=list)
    #: Which renderer speaks this engine's command line, for an engine whose
    #: name this build does not know: ``vllm``, ``sglang``, ``llama-cpp`` or
    #: ``solo`` (see ``registry.RENDERERS``). Unset, the engine's name decides,
    #: then ``multi_node.style``, then the spec-driven solo renderer — so a new
    #: single-node engine needs only its spec in the index, not a release.
    renderer: str | None = None

    @field_validator("cache_mounts", mode="after")
    @classmethod
    def _cache_mounts_under_home_caches(cls, value: list[str]) -> list[str]:
        """Keep a spec's cache mounts to directories that are caches.

        A spec chooses host directories the engine container may write, so it
        may name only a place under the operator's home that is not one of the
        directories that hold credentials or configuration. The rest is
        dropped with a warning and the spec stays usable.
        """
        kept: list[str] = []
        for raw in value:
            reason = cache_mount_refusal(raw)
            if reason:
                logger.warning("Ignoring engine cache mount %r: %s", raw, reason)
            else:
                kept.append(raw)
        return kept


#: Directories directly under the home that a spec may mount besides a named
#: directory of ``~/.cache``: the caches the published engine specs use
#: (``vllm.yaml``: ``~/.triton`` and ``~/.tilelang``; ``sglang.yaml``:
#: ``~/tiktoken_encodings``). Compared case-folded.
CACHE_HOME_DIRS = frozenset({".triton", ".tilelang", "tiktoken_encodings"})

#: This product's own state under ``~/.cache``: never mounted into an engine.
_OWN_STATE = ".cache/spark-pulse"


#: Names under ``~/.cache`` that hold credentials, never a cache. Matched as a
#: whole name (``exact``) or as part of one (``part``), case-folded.
_CREDENTIAL_EXACT = frozenset(
    {"ssh", "gnupg", "gpg", "aws", "azure", "gcloud", "kube", "docker", "pki"}
)
_CREDENTIAL_PART = (
    "keyring",
    "keychain",
    "secret",
    "credential",
    "token",
    "password",
    "passwd",
    "oauth",
    "netrc",
)


def cache_mount_refusal(raw: str) -> str | None:
    """Why a spec's cache mount is not allowed, or ``None`` when it is.

    An allowlist: a named directory under ``~/.cache`` (spelled exactly so,
    never ``~/.cache`` itself, which holds every other program's caches, and
    never a name that says credentials), or one of :data:`CACHE_HOME_DIRS`.
    Refusals compare case-folded after normalising, so no spelling of this
    product's own ``~/.cache/spark-pulse`` (or anything under it) gets in. A
    path with ``..`` is refused rather than resolved.
    """
    if not isinstance(raw, str) or not raw.startswith("~/"):
        return "must be under ~/"
    exact = [p for p in raw[2:].split("/") if p not in ("", ".")]
    if ".." in exact:
        return "must not contain .."
    if not exact:
        return "must name a directory below ~/"
    folded = [p.casefold() for p in exact]
    relative = "/".join(folded)
    if relative == _OWN_STATE or relative.startswith(_OWN_STATE + "/"):
        return "~/.cache/spark-pulse is this product's own state"
    if folded[0] == ".cache":
        if exact[0] != ".cache":
            return "write ~/.cache exactly"
        if len(exact) == 1:
            return (
                "~/.cache itself holds every program's caches; name a directory in it"
            )
        name = folded[1]
        if name in _CREDENTIAL_EXACT or any(w in name for w in _CREDENTIAL_PART):
            return f"~/.cache/{exact[1]} looks like credentials, not a cache"
        return None
    if exact[0] in CACHE_HOME_DIRS:
        return None
    return "must be a named directory under ~/.cache"


class EngineCapabilities(BaseModel):
    """What an engine image claims it can do.

    ``solo``, ``cluster`` and ``mesh`` are the three topology sizes, and
    :meth:`Engine.supports_size` is the one place that reads them:

    * ``solo`` — one node.
    * ``cluster`` — two nodes, the size NVIDIA publishes guidance for.
    * ``mesh`` — three or four nodes. NVIDIA gives two ways to get there: a
      QSFP switch, or — at three nodes only — a switchless ring cabling port 0
      of one Spark into port 1 of the next
      (https://build.nvidia.com/spark/nccl/three-sparks). Either way the
      arrangement is not more of a pair: the ring needs NCCL settings a pair
      does not, and daisy-chaining three Sparks is reported to sustain only
      100G between each pair rather than 200G (``spark-vllm-docker``
      ``docs/NETWORKING.md`` line 43 — NVIDIA publishes no ring bandwidth
      figure either way). Tensor parallelism is also documented as wanting a
      power-of-two node count (line 6). So an engine that has only ever been
      arranged as a pair must claim this rather than be assumed to generalise.

    None of these is a claim that the size has been *run*; it is a claim that
    the engine renders and is documented for it. See
    :data:`MAX_CLUSTER_NODES` for the ceiling no engine may claim past.

    ``serves`` is the other kind of claim: which of a recipe's ``serves``
    kinds this image is launched for. Empty, as in every spec written before
    the field, the renderer class decides (:attr:`Engine.serves`). A spec that
    lists kinds claims exactly those, in place of the class's — it is how an
    engine that exists only in an index can serve anything but chat. Unlike
    the sizes, this one *is* a claim that the kind has been launched: the
    spec's ``verified`` is where that run is recorded.
    """

    model_config = ConfigDict(extra="allow")

    mods: bool = False
    pr_mods: bool = False
    solo: bool = True
    cluster: bool = False
    mesh: bool = False
    serves: list[str] = Field(default_factory=list)


class EngineVerification(BaseModel):
    model_config = ConfigDict(extra="allow")

    nodes: int
    model: str
    date: str
    tp: int | None = None
    pp: int | None = None
    notes: str = ""


#: The platforms of nodes that run no container and that an agent is built for.
ARTIFACT_PLATFORMS = frozenset({"darwin/arm64"})


#: The agent's name for the language model macOS ships (``apple_model.rs``).
APPLE_MODEL = "apple-model"

#: The ``runtime.model_arg`` of an engine that has its model in it.
NO_MODEL_ARG = "none"


class EngineArtifact(BaseModel):
    """An engine as a program, for a node that runs no container.

    An ``archive`` is downloaded. A ``system`` one is part of the node's own
    system, served by the agent: ``entry`` names it, and there is nothing to
    fetch (#562).

    An archive is held to the rules the agent's ``FetchArtifact`` holds it to
    (``agent/src/executor/artifacts.rs``), so an index cannot name a build a
    node would then refuse.
    """

    model_config = ConfigDict(extra="allow")

    #: ``archive`` is a gzipped tar.
    kind: Literal["archive", "system"] = "archive"
    #: Without a login in it: the URL is shown by the API.
    url: str = Field(default="", pattern=r"^(https://[^\s/@]+/\S+)?$")
    #: Of the archive, lower-case hex.
    sha256: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    #: Of the archive, in bytes.
    size: int = Field(default=0, ge=0)
    #: The program's path inside the archive, or the system's name for it.
    entry: str

    @field_validator("entry")
    @classmethod
    def _inside_the_archive(cls, value: str) -> str:
        if any(part in ("", ".", "..") for part in value.split("/")):
            raise ValueError("not a path inside the archive")
        return value

    @model_validator(mode="after")
    def _whole(self) -> EngineArtifact:
        fetched = (self.url, self.sha256, self.size)
        if self.kind == "archive" and not all(fetched):
            raise ValueError("an archive needs its url, sha256 and size")
        if self.kind == "system" and (any(fetched) or self.entry != APPLE_MODEL):
            raise ValueError(
                "a system engine is one the agent knows, and is not fetched"
            )
        return self


class EngineSpec(BaseModel):
    """One engine image definition, parsed from an ``engine.yaml``."""

    model_config = ConfigDict(extra="allow")

    schema_version: str = "1"
    engine: str
    variant: str = "default"
    description: str = ""
    image: str = ""
    version: str = "0.0.0"
    framework_version: str = ""
    """Version of the serving framework *inside* the image (``0.28.1``).

    Distinct from :attr:`version`, which is the image build. A launch flag is
    only safe to render when the framework in the image understands it, so
    this is what :meth:`Engine.version_supported` checks.
    """
    tag: str | None = None
    digest: str | None = None
    legacy_tags: list[str] = Field(default_factory=list)
    # False when the index says this image was never published. Pulling such a
    # reference returns a 403 rather than an image, so it must not be offered.
    available: bool = True
    arch: list[str] = Field(default_factory=lambda: ["linux/arm64"])
    gpu_arch: list[str] = Field(default_factory=list)
    #: The builds for nodes that run no container, by platform
    #: (``darwin/arm64``). ``arch`` is the image's platforms and never lists
    #: these.
    artifacts: dict[str, EngineArtifact] = Field(default_factory=dict)
    sources: dict[str, Any] = Field(default_factory=dict)
    build_args: dict[str, Any] = Field(default_factory=dict)
    runtime: EngineRuntime = Field(default_factory=EngineRuntime)
    capabilities: EngineCapabilities = Field(default_factory=EngineCapabilities)
    verified: list[EngineVerification] = Field(default_factory=list)
    source: str = "index"
    """Where this spec came from: the index reference it was read from, or
    ``simulation`` for simulation's fixed index."""

    @model_validator(mode="after")
    def _no_image_no_platforms(self) -> EngineSpec:
        """An engine that is only a download has no image for any platform,
        whatever ``arch`` says or defaults to."""
        if self.artifacts and not self.image:
            self.arch = []
        return self

    @field_validator("artifacts", mode="before")
    @classmethod
    def _drop_unusable_artifacts(cls, value: Any) -> dict[str, Any]:
        """Leave out a build no node could run, and keep the engine.

        A refusal here would take the whole spec out of the index, its image
        included, for a mistake in a build only a Mac reads.
        """
        if not isinstance(value, dict):
            if value is not None:
                logger.warning("Ignoring an engine's artifacts: not a mapping")
            return {}
        kept: dict[str, Any] = {}
        for platform, artifact in value.items():
            if platform not in ARTIFACT_PLATFORMS:
                logger.warning("Ignoring an engine's artifact for %s", platform)
                continue
            try:
                kept[str(platform)] = EngineArtifact.model_validate(artifact)
            except ValidationError as exc:
                # Never the values: a URL can carry a token.
                wrong = "; ".join(
                    f"{'.'.join(map(str, error['loc'])) or 'artifact'}: {error['type']}"
                    for error in exc.errors(include_input=False)
                )
                logger.warning("Ignoring an engine's %s artifact: %s", platform, wrong)
        return kept

    @property
    def key(self) -> str:
        return f"{self.engine}/{self.variant}"

    @property
    def image_ref(self) -> str:
        """Fully qualified image reference (``repo:tag`` or ``repo@digest``)."""
        if not self.image:
            return ""
        if self.digest:
            return f"{self.image}@{self.digest}"
        tag = self.tag or self.version
        if "/" in tag:  # already a full reference
            return tag
        return f"{self.image}:{tag}"

    def summary(self) -> dict[str, Any]:
        """Compact dict for the REST layer."""
        return {
            "engine": self.engine,
            "variant": self.variant,
            "key": self.key,
            "description": self.description,
            "image": self.image,
            "image_ref": self.image_ref,
            "version": self.version,
            "tag": self.tag or self.version,
            "digest": self.digest,
            "legacy_tags": list(self.legacy_tags),
            "capabilities": self.capabilities.model_dump(),
            "verified": [v.model_dump() for v in self.verified],
            "ports": self.runtime.ports.model_dump(),
            "readiness": self.runtime.readiness,
            "models_endpoint": self.runtime.models_endpoint,
            "metrics": self.runtime.metrics,
            "source": self.source,
        }


# ── Topology and rendering result ────────────────────────────────────────────


@dataclass
class NodeInfo:
    """One node participating in a launch."""

    host: str
    ip: str = ""
    eth_if: str = ""
    ib_if: str = ""
    #: Whether this machine is cabled as the switchless mesh — all four CX7
    #: ports up, port 0 of one Spark into port 1 of the next. It carries three
    #: NCCL settings a single-cable fabric must not get; see
    #: :data:`~spark_pulse.tools.discovery.MESH_NCCL_ENV`.
    mesh: bool = False
    #: Every address this machine holds on the ConnectX fabric, as a *verified*
    #: fabric apply read them back and wrote them onto its registry record
    #: (``routers/fabric.py::_pin_record``). Empty means no apply has verified
    #: one, never that a cable is absent — the control plane does not guess a
    #: fabric address, it reports the one it configured. A launch that names a
    #: node still names :meth:`address`; this is the second, faster wire, for
    #: the one kind of traffic that is worth moving onto it (see
    #: :func:`spark_pulse.engines.llama_cpp.rpc_endpoint`).
    fabric_addresses: tuple[str, ...] = ()

    def address(self) -> str:
        return self.ip or self.host

    @classmethod
    def local(cls) -> NodeInfo:
        """This machine, as a node.

        The address is loopback rather than the fabric IP: a one-node launch
        talks to itself, and loopback stays valid when the fabric link is down
        or unaddressed. No interface names, because pinning one is only ever
        right above a single node (see :meth:`Engine.pinning_env`).
        """
        return cls(host=socket.gethostname() or "localhost", ip="127.0.0.1")


@dataclass
class Topology:
    """How many nodes take part and which one is the head.

    Total: there is always at least one node, and it is always a real one. An
    empty node list means "just this machine", so every size is rendered the
    same way and no caller has to ask whether a node exists.
    """

    nodes: list[NodeInfo] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.nodes:
            self.nodes = [NodeInfo.local()]

    @property
    def size(self) -> int:
        return len(self.nodes)

    @property
    def is_solo(self) -> bool:
        """One node. For display and record keeping — never a code path."""
        return self.size == 1

    @property
    def head(self) -> NodeInfo:
        return self.nodes[0]

    def node(self, rank: int) -> NodeInfo | None:
        if 0 <= rank < len(self.nodes):
            return self.nodes[rank]
        return None

    @classmethod
    def solo(cls, node: NodeInfo | None = None) -> Topology:
        """A one-node topology: *node*, or this machine."""
        return cls(nodes=[node or NodeInfo.local()])


@dataclass
class LaunchScript:
    """A rendered per-rank launch: the bash text plus the env it needs."""

    node_rank: int
    command: str
    env: dict[str, str] = field(default_factory=dict)
    host: str = ""
    script: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_rank": self.node_rank,
            "host": self.host,
            "command": self.command,
            "env": dict(self.env),
            "script": self.script,
        }


class EngineError(ValueError):
    """Raised when a launch cannot be rendered."""


_VERSION_RE = re.compile(r"(\d+(?:\.\d+)*)")


def parse_version(text: str) -> tuple[int, ...]:
    """The leading dotted integers of a version string.

    ``0.28.1rc1.dev345+g4cc0cb6f7`` is ``(0, 28, 1)``; anything with no
    leading number at all is ``()``, meaning "unknown".
    """
    match = _VERSION_RE.match(str(text).strip().lstrip("vV"))
    if not match:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


# ── Base class ───────────────────────────────────────────────────────────────


class Engine:
    """Base class for engine plugins."""

    name: str = ""

    min_framework_version: tuple[int, ...] = ()
    """Oldest framework version that understands what this engine renders.

    Empty means the renderer makes no version demand.
    """

    parallelism_in_command: bool = True
    """Whether the rendered command states how many GPUs the launch wants.

    True for both rendezvous engines: ``-tp``/``-pp``/``-dp`` are on the
    command line, so ``intent._check_capacity`` reads the shape off it
    and refuses a launch that does not fit the nodes. False for llama.cpp's
    RPC style, which says it structurally instead — one ``ggml-rpc-server``
    per worker, every one of them named on the head's ``--rpc`` list, so the
    launch occupies exactly the nodes it was planned across and there is
    nothing on the command line to parse. Reading a missing ``-tp`` there as
    "this launch wants one GPU" would refuse a two-node deploy that is
    correct.
    """

    serves: frozenset[str] = frozenset({"chat"})
    """What this engine can be launched to serve, by a recipe's ``serves``.

    Chat only unless a subclass knows the flag that turns its server into
    something else *and* renders it. Deliberately narrower than what the
    frameworks can do — SGLang has ``--is-embedding`` and ``llama-server``
    ``--embedding`` — because a kind this renderer has never launched would be
    a promise made on the strength of someone else's documentation. An engine
    that does not claim a kind refuses the recipe in :meth:`supports`, which is
    both the plan-time check and what the recipe page's engine table reads.

    This is the class's claim, and it holds for every spec that says nothing.
    A spec that lists ``capabilities.serves`` claims exactly those kinds
    instead: the list replaces this set, it is not added to it, so an image
    launched only for pictures does not also promise chat. Nothing is rendered
    for a kind on the strength of the spec alone — its ``serve`` command and
    ``runtime.extra_args`` have to be the whole of what the kind needs.
    """

    def __init__(self, spec: EngineSpec):
        self.spec = spec
        if spec.capabilities.serves:
            self.serves = frozenset(spec.capabilities.serves)
        # The name a recipe's ``engines:`` block is keyed by is the spec's, so
        # a renderer shared by several engines (``renderer: vllm`` on a vLLM
        # fork, or the generic one) answers to each engine's own name.
        self.name = spec.engine or type(self).name

    @property
    def dialect(self) -> str:
        """The framework this renderer speaks — ``vllm`` for a vLLM fork —
        or the engine's own name when the renderer is the generic one."""
        return type(self).name or self.name

    @property
    def answers_to(self) -> tuple[str, ...]:
        """Every engine name a recipe may use for this engine, own name first.

        A fork rendered as vLLM runs a recipe written for vLLM: the flags in
        its ``engines.vllm`` block, or a v1 command, are that dialect's. Its
        own name still comes first, so a block written for the fork wins.
        """
        return tuple(dict.fromkeys((self.name, self.dialect)))

    # -- declarative accessors, all driven by engine.yaml ------------------

    def default_image(self) -> str:
        """Fully qualified default image reference for this engine."""
        return self.spec.image_ref

    def cache_mounts(self) -> list[str]:
        """Host cache paths this engine wants mounted into the container."""
        return list(self.spec.runtime.cache_mounts)

    def container_profile(self) -> dict[str, Any]:
        """Container resource profile (privileged, shm, ulimits, devices…)."""
        return self.spec.runtime.container.model_dump()

    def readiness_path(self) -> str:
        return self.spec.runtime.readiness

    def models_path(self) -> str | None:
        """Endpoint that reports the served model id, if the engine has one.

        Distinct from :meth:`readiness_path`: SGLang answers readiness on
        ``/health`` but only names the model on ``/v1/models``.
        """
        return self.spec.runtime.models_endpoint

    def metrics_path(self) -> str | None:
        return self.spec.runtime.metrics

    def api_port(self) -> int:
        return self.spec.runtime.ports.api

    def rendezvous_port(self) -> int | None:
        return self.spec.runtime.ports.rendezvous

    def rpc_port(self) -> int | None:
        """The port every rank *above zero* listens on, if this engine has one.

        ``None`` for both rendezvous engines, and that is the whole point of
        the distinction: there the head binds the rendezvous port and a worker
        binds nothing, so a port check belongs on the head. llama.cpp's RPC
        style is the other way round — the workers are the servers — and
        :class:`~spark_pulse.engines.llama_cpp.LlamaCppEngine` is the one
        engine that answers with a port.
        """
        return None

    def rpc_endpoints(self, topology: Topology) -> list[dict[str, Any]]:
        """Which address the head will dial each worker on, and why that one.

        Empty for every engine that forms a rendezvous: there the ranks find
        each other at the addresses they are named by, and there is no second
        choice to report. llama.cpp's RPC style is the one that chooses — see
        :func:`spark_pulse.engines.llama_cpp.rpc_endpoint` — and the plan
        carries what it answers on rank zero so the choice is visible before
        the deploy rather than inferred from a token rate afterwards.
        """
        return []

    def resolves_model_file(self) -> bool:
        """Whether the control plane picks the model *file* for this engine.

        False for every engine that is handed a model *id* and resolves the
        bytes itself from a local cache it shares with us — vLLM, SGLang and
        the solo engines all read the same snapshot the catalogue lists, so
        naming the repository is naming the file.

        True only where the engine would otherwise fetch its own second copy.
        llama.cpp is the one that does: ``-hf`` makes ``llama-server``
        download the GGUF into ``LLAMA_CACHE``, beside the copy the control
        plane already holds in the Hugging Face cache and already replicates
        to every node. See :mod:`spark_pulse.engines.llama_cpp`.
        """
        return False

    def choose_model_file(
        self, recipe: dict[str, Any], snapshot_files: list[str]
    ) -> tuple[str, str]:
        """Which file of the node's snapshot to serve, and why that one.

        ``snapshot_files`` are the repo-relative paths the node answered with
        (``ListSnapshot``), already filtered to the ones that resolve. The
        answer is ``(path, reason)``; an empty path means *this engine's own
        resolution stands*, and the reason says why — which is what the plan
        reports as a warning, because it costs a second download.

        Pure: the I/O is the caller's, so the rule can be read and tested
        without a node.
        """
        return "", ""

    def model_patterns(self, recipe: dict[str, Any]) -> list[str]:
        """Which files of the model's repository this run needs.

        ``allow_patterns`` for a download made on this run's behalf; empty
        means the whole repository, which is what every engine handed a model
        id reads. Pure, like :meth:`choose_model_file`, and the same rule: an
        engine that picks one file out of a repository says which here, so the
        download fetches that file and not every packing beside it.
        """
        return []

    def supports_mods(self) -> bool:
        return bool(self.spec.capabilities.mods)

    def framework_version(self) -> str:
        """The serving framework version in this engine's image, if declared.

        Falls back to ``sources.<engine>.version`` so a spec that pins the
        framework as a source need not repeat itself. Empty means unknown.
        """
        if self.spec.framework_version:
            return str(self.spec.framework_version)
        source = self.spec.sources.get(self.name) or self.spec.sources.get(self.dialect)
        if isinstance(source, dict) and source.get("version"):
            return str(source["version"])
        return ""

    def version_supported(self) -> tuple[bool, str]:
        """Whether the image can run what this engine renders.

        ``(False, reason)`` refuses the launch. ``(True, reason)`` with a
        non-empty reason is a warning: the spec declares no framework version,
        so the demand can be stated but not checked.
        """
        required = self.min_framework_version
        if not required:
            return True, ""
        wanted = ".".join(str(p) for p in required)
        declared = self.framework_version()
        found = parse_version(declared)
        if not found:
            return True, (
                f"engine '{self.spec.key}' declares no {self.dialect} version, so "
                f"it cannot be checked against the {self.dialect} >= {wanted} the "
                "rendered launch flags need"
            )
        if found < required:
            return False, (
                f"engine '{self.spec.key}' carries {self.dialect} {declared}, but "
                f"the rendered launch flags (--nnodes/--node-rank/--master-addr"
                f"/--master-port) need {self.dialect} >= {wanted}; pick a newer "
                "engine image or variant"
            )
        return True, ""

    def supports_size(self, node_count: int) -> tuple[bool, str]:
        """Whether this engine claims the topology size; else why not.

        The three ``capabilities`` flags are the engine's own claim, taken
        from its ``engine.yaml``, and this is the only place that reads them.
        A claim is about rendering and published guidance, never about
        hardware verification — an engine that renders four ranks correctly
        has still never been run on four machines here.

        Sizes above :data:`MAX_CLUSTER_NODES` are refused for every engine,
        whatever it claims, because there is no published configuration to
        render against.
        """
        if node_count < 1:
            return False, "a deployment needs at least one node"
        caps = self.spec.capabilities
        if node_count == 1:
            if not caps.solo:
                return False, (
                    f"engine '{self.spec.key}' does not support a single-node "
                    "deployment; it declares solo: false"
                )
            return True, ""
        if node_count > MAX_CLUSTER_NODES:
            return False, (
                f"{node_count} nodes is more than the {MAX_CLUSTER_NODES} this "
                "hardware has a published topology for: NVIDIA documents two "
                "nodes over the direct link and a three- or four-node mesh, "
                f"and nothing above four. Deploy on at most {MAX_CLUSTER_NODES} "
                "nodes"
            )
        if not caps.cluster:
            return False, (
                f"engine '{self.spec.key}' does not support multi-node "
                f"deployment; it declares cluster: false, so {node_count} "
                "nodes cannot be rendered. Deploy it on one node, or pick an "
                "engine variant that declares cluster support"
            )
        if node_count >= 3 and not caps.mesh:
            return False, (
                f"engine '{self.spec.key}' declares mesh: false, so it claims "
                f"only the two-node arrangement, not {node_count} nodes. "
                "Above two, NVIDIA's reference wants a QSFP switch or — at "
                "three nodes — a switchless ring cabling port 0 of one Spark "
                "into port 1 of the next; a daisy chain sustains 100G between "
                "each pair rather than 200G, so it is a different "
                "configuration rather than more of the same. Deploy on two "
                "nodes, or pick an engine variant that declares mesh support"
            )
        return True, ""

    def pinning_env(
        self, eth_if: str, ib_if: str, node_count: int, mesh: bool = False
    ) -> dict[str, str]:
        """Interface pinning — the one thing that differs at a single node.

        Everything else about a launch is rendered identically at every size.
        This is not, and the gate belongs here rather than spread across the
        engines.

        ``NCCL_SOCKET_IFNAME`` and ``GLOO_SOCKET_IFNAME`` are find-or-fail: a
        collective told to use ``enp1s0f0np0`` dies if that interface is
        missing rather than choosing another. NCCL's selection code says so in
        as many words — ``// Specified by user : find or fail`` in
        ``src/misc/socket.cc`` — and its callers turn an empty result into
        ``WARN("Bootstrap : no socket interface found")``. ``NCCL_IB_HCA`` is
        *not* find-or-fail: a name that matches no device leaves NCCL with
        zero IB devices, which disables the IB plugin and silently falls back
        to TCP sockets at INFO level. That is worse than an error, not better,
        which is why the pre-flight checks the names.

        Pinning the fabric is right when ranks talk across machines and wrong
        when there is only one machine, which never touches the fabric at all.
        A solo deployment used to get none of these because its topology
        carried no nodes; now that a size-one topology carries a real node,
        the gate is what keeps them off that path.

        One variable is still worth setting alone: ``GLOO_SOCKET_IFNAME=lo``.
        Gloo otherwise calls ``gethostname()`` and resolves it to pick an
        interface (``ProcessGroupGloo.cpp``, ``createDefaultDevice``), warning
        and falling back to loopback when that does not resolve. Loopback is
        the right answer for a single node anyway — and only for a single
        node, which is why this sits behind the same gate.

        ``mesh`` adds the three NCCL settings upstream writes into ``.env``
        when it finds four CX7 ports up (``autodiscover.sh`` lines 186-190).
        They configure NCCL itself rather than the serving framework, so both
        engines get them, and a single-cable fabric must not: subnet-aware
        routing and a disabled NIC merge are corrections for a ring whose
        links land on different subnets, which a pair does not have.
        """
        if node_count <= 1:
            return {"GLOO_SOCKET_IFNAME": "lo"}
        env = self._fabric_env(eth_if, ib_if)
        if mesh:
            from spark_pulse.tools.discovery import MESH_NCCL_ENV

            env.update(MESH_NCCL_ENV)
        return env

    def _fabric_env(self, eth_if: str, ib_if: str) -> dict[str, str]:
        """Fabric pinning for this engine. Only called above one node."""
        env: dict[str, str] = {}
        if eth_if:
            env["NCCL_SOCKET_IFNAME"] = eth_if
            env["GLOO_SOCKET_IFNAME"] = eth_if
        if ib_if:
            env["NCCL_IB_HCA"] = ib_if
        return env

    def base_env(
        self,
        node_ip: str = "",
        eth_if: str = "",
        ib_if: str = "",
        node_count: int = 1,
        mesh: bool = False,
    ) -> dict[str, str]:
        """Environment shared by every rank. Subclasses extend this."""
        env = self.pinning_env(eth_if, ib_if, node_count, mesh)
        env.update(self.spec.runtime.env)
        return env

    # -- to implement ------------------------------------------------------

    def render(
        self,
        recipe: dict[str, Any],
        model: str | None = None,
        params: dict[str, Any] | None = None,
        extra_args: list[str] | None = None,
        topology: Topology | None = None,
        node_rank: int = 0,
        model_file: str = "",
    ) -> LaunchScript:
        """Render one rank's launch.

        ``model_file`` is the path *inside the container* of the file the
        control plane resolved for this launch — empty unless
        :meth:`resolves_model_file` is true and the node the rank runs on was
        found to hold it. Every other engine ignores it: being handed a model
        id is what they want, and a path would be a second way to say the
        same thing.
        """
        raise NotImplementedError

    def supports(self, recipe: dict[str, Any]) -> tuple[bool, str]:
        """Whether this engine can run *recipe*; second item is the reason.

        Three signals, in order, and then what the recipe serves:

        * a top-level ``command`` template is written in one engine's flags and
          pins the recipe to it (a v1 recipe names no engine and is vLLM's);
        * an ``engines`` block (or the flattened list of engine names the API
          serves) enumerates the engines the recipe describes;
        * ``engine`` alone is only the *default* engine, so it pins nothing —
          except when the recipe says nothing else about engines at all.
        """
        command = str(recipe.get("command") or "").strip()
        pin = recipe.get("engine") or ("vllm" if command else None)
        if command and pin not in self.answers_to:
            return (
                False,
                (
                    f"recipe carries an engine-specific command for '{pin}' "
                    f"({pin} flags cannot run on {self.name})"
                ),
            )
        declared = self.declared_engines(recipe)
        if declared:
            if not set(self.answers_to) & set(declared):
                return False, f"recipe only declares engines: {', '.join(declared)}"
        elif pin and pin not in self.answers_to:
            return False, f"recipe names engine '{pin}'"
        # Absent is chat — the same default ``recipe_schema.serves_of`` reads,
        # restated rather than imported because ``tools`` imports this package.
        kind = str(recipe.get("serves") or "chat")
        if kind not in self.serves:
            return False, (
                f"recipe serves {kind}, and {self.name} here serves only "
                f"{', '.join(sorted(self.serves))}"
            )
        return True, ""

    # -- helpers shared by concrete engines --------------------------------

    @staticmethod
    def declared_engines(recipe: dict[str, Any]) -> list[str]:
        """Engine names a recipe declares.

        A parsed v2 document carries ``engines`` as a mapping; the flattened
        payload the API serves carries it as a list of names, with the mapping
        kept under ``engine_specs``. Both are understood.
        """
        for key in ("engines", "engine_specs"):
            value = recipe.get(key)
            if isinstance(value, dict) and value:
                return sorted(value)
            if isinstance(value, (list, tuple)) and value:
                return [str(v) for v in value]
        return []

    def _engine_block(self, recipe: dict[str, Any]) -> dict[str, Any]:
        """This engine's per-engine override block, from either shape."""
        for key in ("engine_specs", "engines"):
            value = recipe.get(key)
            if isinstance(value, dict):
                for name in self.answers_to:
                    block = value.get(name)
                    if isinstance(block, dict):
                        return block
        return {}

    def block_mods(self, recipe: dict[str, Any]) -> list[str]:
        """Mods for this engine.

        A per-engine block wins outright, for the same reason ``_block_env``
        does: the flattened payload's top-level ``mods`` belongs to whichever
        engine the recipe defaults to.
        """
        block = self._engine_block(recipe)
        source = block.get("mods") if isinstance(block.get("mods"), list) else None
        if source is None and not block:
            source = recipe.get("mods")
        return [str(m) for m in (source or [])]

    def block_env(self, recipe: dict[str, Any]) -> dict[str, str]:
        """Public alias for :meth:`_block_env`, used by the deploy runtime."""
        return self._block_env(recipe)

    def block_memory_bytes(self, recipe: dict[str, Any]) -> int | None:
        """What the recipe says a run on this engine takes from a node.

        ``engines.<name>.memory_gib``, in bytes; ``None`` when the recipe does
        not say, or says something that is not a positive number.
        """
        try:
            gib = float(self._engine_block(recipe).get("memory_gib"))
        except (TypeError, ValueError):
            return None
        return int(gib * 2**30) if gib > 0 else None

    def block_stages(self, recipe: dict[str, Any]) -> list[dict[str, Any]]:
        """``engines.<name>.stages`` for this engine; empty when not written.

        One mapping per stage of a multi-stage server, in stage order: the
        overrides vLLM-Omni takes for that stage (``gpu_memory_utilization``
        first of all). Only an engine in :data:`STAGE_ENGINES` is handed it;
        the recipe parser refuses it on any other.
        """
        stages = self._engine_block(recipe).get("stages")
        if not isinstance(stages, list):
            return []
        return [dict(s) if isinstance(s, dict) else {} for s in stages]

    def block_stage_fraction(self, recipe: dict[str, Any]) -> float | None:
        """The memory fraction the recipe's stages take together, if it says.

        The sum of every stage's ``gpu_memory_utilization`` (each is a share of
        the whole device). ``None`` unless every stage names one: a stage left
        at the engine's default would make the sum a guess.
        """
        stages = self.block_stages(recipe)
        if not stages:
            return None
        try:
            total = sum(float(s["gpu_memory_utilization"]) for s in stages)
        except (KeyError, TypeError, ValueError):
            return None
        return total if 0 < total <= 1 else None

    def stage_overrides_arg(self, recipe: dict[str, Any]) -> str:
        """``--stage-overrides '<json>'`` rendered from the recipe's stages.

        vLLM-Omni keys its overrides by stage index as a string
        (``{"0": {...}, "1": {...}}``); an empty stage is left out so it keeps
        the server's own settings.
        """
        stages = self.block_stages(recipe)
        if not stages:
            return ""
        if self.name not in STAGE_ENGINES:
            raise EngineError(
                f"recipe sets engines.{self.name}.stages, and only "
                f"{', '.join(sorted(STAGE_ENGINES))} takes per-stage settings"
            )
        overrides = {str(i): s for i, s in enumerate(stages) if s}
        if not overrides:
            return ""
        return "--stage-overrides " + shlex.quote(
            json.dumps(overrides, separators=(",", ":"), sort_keys=True)
        )

    def _block_args(self, recipe: dict[str, Any]) -> str:
        """The engine-specific argument tail, normalised to one string."""
        args = self._engine_block(recipe).get("args")
        if args is None:
            args = recipe.get("args")
        if args is None:
            return ""
        if isinstance(args, (list, tuple)):
            return " ".join(str(a) for a in args)
        return str(args)

    def _block_env(self, recipe: dict[str, Any]) -> dict[str, str]:
        """Environment for this engine.

        A per-engine block wins outright rather than merging: the flattened
        payload's top-level ``env`` belongs to whichever engine the recipe
        defaults to, so merging it would leak one engine's variables into
        another's launch.
        """
        block = self._engine_block(recipe)
        source = block.get("env") if isinstance(block.get("env"), dict) else None
        if source is None and not block:
            source = recipe.get("env")
        return {str(k): str(v) for k, v in (source or {}).items()}

    def _resolved_params(
        self, recipe: dict[str, Any], params: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Recipe defaults merged with caller overrides (overrides win)."""
        merged: dict[str, Any] = dict(recipe.get("defaults") or {})
        merged.update(recipe.get("params") or {})
        for key, value in (params or {}).items():
            if value is not None:
                merged[key] = value
        return merged

    def _resolved_model(self, recipe: dict[str, Any], model: str | None) -> str:
        resolved = model or recipe.get("model") or ""
        if not resolved or resolved == "unknown":
            raise EngineError("no model: the recipe has none and none was supplied")
        return str(resolved)

    def _flag_args(
        self,
        params: dict[str, Any],
        order: tuple[str, ...] = (),
        only: tuple[str, ...] | None = None,
    ) -> list[str]:
        """Map engine-neutral params onto this engine's CLI flags.

        ``order`` puts the named keys first; anything else declared in
        ``param_flags`` follows in spec order. ``only`` restricts the output to
        the named keys.
        """
        flags = self.spec.runtime.param_flags
        keys = [k for k in order if k in flags]
        keys += [k for k in flags if k not in order]
        args: list[str] = []
        for key in keys:
            if only is not None and key not in only:
                continue
            value = params.get(key)
            if value is None or value == "":
                continue
            args.extend([flags[key], str(value)])
        return args

    @staticmethod
    def _quote_extra(extra_args: list[str] | None) -> str:
        if not extra_args:
            return ""
        return " ".join(shlex.quote(str(a)) for a in extra_args)

    @staticmethod
    def _env_exports(env: dict[str, str]) -> list[str]:
        return [f'export {k}="{v}"' for k, v in env.items()]

    def _script(self, env: dict[str, str], command: str) -> str:
        lines = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
        lines.extend(self._env_exports(env))
        if env:
            lines.append("")
        lines.append(command)
        return "\n".join(lines) + "\n"
