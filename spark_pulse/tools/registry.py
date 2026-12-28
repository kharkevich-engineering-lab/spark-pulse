"""The control node's image registry, and digest-preserving seeding.

Multi-node distribution used to be ``docker save | ssh docker load``. Measured
on a real image, that round trip **changes the image digest** and comes back
with an empty ``RepoDigests``, and it puts 2.15 times more bytes on the wire
because the save format stores layers uncompressed. We deploy by digest-pinned
reference, so a node seeded that way cannot resolve the reference it was
handed, and its next pull re-downloads every layer instead of reusing them.

The replacement is a registry on the control node. Nodes pull from it over the
LAN, **anonymously**: no upstream credential is ever copied to a node, which is
the point of the arrangement (section 3.4 of the cluster-agent plan). The
upstream credential lives in the control node's ``secrets.json`` and is read
here only to authenticate the control node's own fetch.

Two shapes, both verified to preserve the digest byte-identically at every hop:

``local`` (the default)
    A full registry, seeded deliberately with :func:`seed`. Nothing appears in
    it that we did not put there, so a fixed cluster gets determinism.

``proxy``
    A pull-through cache holding the upstream credential and serving the LAN
    anonymously. Convenient, but distribution's cached-blob expiry has a
    long-standing sharp edge, so the cache TTL is pinned to never expire and
    this is not the default.

Everything that touches the outside world goes through two injectable seams —
a :class:`CommandRunner` for the docker and skopeo CLIs, and a head-request
callable for the registry HTTP API — so ``spark_pulse.mock.registry`` runs
*this* module's logic over simulated transports rather than reimplementing it.

The registry serves plain HTTP, and a node's Docker daemon refuses that
anywhere but ``127.0.0.0/8`` unless ``<control>:5000`` is in its
``insecure-registries`` — root-owned configuration whose change restarts the
daemon and every engine on it. So nothing writes a node's ``daemon.json``.
A node pulls :func:`loopback_reference` (``127.0.0.1:<port>/…``) instead, and
its agent opens that port for the length of the pull as a relay to
:func:`relay_target` (``PullImage.relay``). The name is the same on every
node, which is also how a deploy finds a synced copy without asking where it
came from (``native_runtime._image_on_node``).

The same restriction bites the *control node's own* push, and it was found on
a real two-node cluster: with ``address`` a LAN IP rather than loopback,
``docker push`` to ``<address>:5000`` fails with "server gave HTTP response to
HTTPS client" — Docker's insecure defaults are exactly ``127.0.0.0/8``. A
single-node install never hit this because its cluster-facing address falls
back to loopback (:func:`cluster_address`). :func:`seed` therefore always
pushes to :attr:`RegistrySettings.push_base` (loopback), which
:attr:`RegistrySettings.publish_binds` guarantees the registry container also
listens on; :attr:`RegistrySettings.base` — what a node is told to pull from —
is untouched. The registry does not care which host:port prefix reached it,
so the digest a node ends up with after a re-push is unaffected: `_image_rows`
in ``tools/preflight.py`` and the images catalogue in ``tools/images.py`` both
compare by the digest substring after ``@``, never by the registry host.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from spark_pulse.tools import leadership
from spark_pulse.logging_setup import warn_once
from spark_pulse.config import config
from spark_pulse.tools.docker import split_ref

logger = logging.getLogger(__name__)

#: One lock for everything that starts, stops or moves the registry container:
#: a host change, the keep-alive and a seed must not race on
#: ``docker run --name spark-pulse-registry``. Reentrant, since ``converge``
#: and ``ensure_running`` call ``stop`` and ``start`` themselves.
_LIFECYCLE = threading.RLock()


def _serialised(fn: Any) -> Any:
    """Run ``fn`` holding :data:`_LIFECYCLE`."""

    @functools.wraps(fn)
    def locked(*args: Any, **kwargs: Any) -> Any:
        with _LIFECYCLE:
            return fn(*args, **kwargs)

    return locked


# ── Modes ────────────────────────────────────────────────────────────────────

#: A full registry on the control node, seeded deliberately by :func:`seed`.
MODE_LOCAL = "local"
#: A pull-through cache of an upstream registry.
MODE_PROXY = "proxy"
MODES = (MODE_LOCAL, MODE_PROXY)

#: Explicit fetch-once beats a cache whose blob expiry has a sharp edge, and a
#: fixed cluster wants determinism, so a full registry is what we default to.
DEFAULT_MODE = MODE_LOCAL

#: Where the registry runs (#288). ``control`` is this machine, ``off`` keeps
#: none (every node pulls from upstream), and any other value is a node id: the
#: registry then runs on that node, started and seeded through its agent.
HOST_CONTROL = "control"
HOST_OFF = "off"

#: A node-hosted registry keeps its blobs in a named volume unless ``data_dir``
#: is set: the control plane cannot know a peer's ``$HOME``.
NODE_DATA_VOLUME = "spark-pulse-registry-data"

REGISTRY_IMAGE = "registry:3"
CONTAINER_NAME = "spark-pulse-registry"
DEFAULT_PORT = 5000
#: The port the registry listens on *inside* its container.
INTERNAL_PORT = 5000
#: Docker's own insecure-registry default is exactly this block (and
#: ``::1/128``), verified on a DGX Spark — see :meth:`SSHClient.reverse_tunnel`.
#: The control node's own push has to land here regardless of what address
#: nodes are told to pull from.
LOOPBACK = "127.0.0.1"
#: ``proxy.ttl = 0`` disables blob expiry outright. A cached layer that expires
#: mid-cluster is exactly the non-determinism this whole path exists to avoid.
PROXY_TTL_NEVER = "0"
DEFAULT_UPSTREAM = "https://ghcr.io"

#: Secret keys holding the upstream credential. **Control node only.** These
#: are never read into anything a node receives; see :func:`seed`.
UPSTREAM_USER_SECRET = "registry_username"
UPSTREAM_PASSWORD_SECRET = "registry_password"

_MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ACCEPT_MANIFESTS = ", ".join(_MANIFEST_TYPES)

_DIGEST_RE = re.compile(r"^[a-z0-9]+:[0-9a-f]{32,}$")


class RegistryError(RuntimeError):
    """The registry container could not be driven."""


class SeedError(RuntimeError):
    """An image reached the local registry under a different digest.

    Loud on purpose. A silently re-digested image is the defect this module
    replaces, and a node deploying by digest would fail far from the cause.
    """


# ── The command seam ─────────────────────────────────────────────────────────


class CommandResult(NamedTuple):
    """What running one CLI command produced."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    @property
    def message(self) -> str:
        return (self.stderr or self.stdout or "").strip()


class CommandRunner(Protocol):
    """Runs one argv and reports the result. Never raises for exit status."""

    def __call__(self, argv: list[str], timeout: int = 120) -> CommandResult: ...


def subprocess_runner(argv: list[str], timeout: int = 120) -> CommandResult:
    """Run ``argv`` with :mod:`subprocess`, capturing both streams."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        return CommandResult(127, "", str(exc))
    except subprocess.SubprocessError as exc:
        return CommandResult(1, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def _run(runner: CommandRunner | None) -> CommandRunner:
    return runner or subprocess_runner


# ── The HTTP seam ────────────────────────────────────────────────────────────


class HeadRequest(Protocol):
    """A HEAD against the registry API, returning ``(status, headers)``."""

    def __call__(
        self, url: str, headers: dict[str, str], timeout: int = 30
    ) -> tuple[int, dict[str, str]]: ...


def httpx_head(
    url: str, headers: dict[str, str], timeout: int = 30
) -> tuple[int, dict[str, str]]:
    """HEAD ``url`` with httpx, following the registry's redirects."""
    import httpx

    try:
        response = httpx.head(
            url, headers=headers, timeout=timeout, follow_redirects=True
        )
    except httpx.HTTPError as exc:
        raise RegistryError(f"registry HEAD {url} failed: {exc}") from exc
    return response.status_code, {k.lower(): v for k, v in response.headers.items()}


# ── Settings ─────────────────────────────────────────────────────────────────


def _default_data_dir() -> Path:
    return Path.home() / ".local" / "share" / "spark-pulse" / "registry"


@dataclass(frozen=True, slots=True)
class RegistrySettings:
    """Where the control node's registry lives and how it behaves."""

    mode: str = DEFAULT_MODE
    address: str = ""
    port: int = DEFAULT_PORT
    image: str = REGISTRY_IMAGE
    container_name: str = CONTAINER_NAME
    data_dir: str = ""
    upstream: str = DEFAULT_UPSTREAM
    ttl: str = PROXY_TTL_NEVER
    #: ``control``, ``off`` or a node id (#288).
    host: str = HOST_CONTROL
    #: The registered address of the hosting node, when ``host`` is a node.
    host_address: str = ""

    @property
    def on_node(self) -> bool:
        """Whether the registry runs on a node rather than on the control node."""
        return self.host not in (HOST_CONTROL, HOST_OFF)

    @property
    def base(self) -> str:
        """The registry base every node composes its pull reference against."""
        return f"{self.address}:{self.port}"

    @property
    def url(self) -> str:
        """The registry API root, as the control node reaches it."""
        return f"http://{self.base}"

    @property
    def publish(self) -> str:
        """The ``-p`` argument: bound to the cluster-facing address only."""
        return f"{self.address}:{self.port}:{INTERNAL_PORT}"

    @property
    def push_base(self) -> str:
        """Where *this host's own* docker/skopeo must push.

        ``base`` is what nodes are told to pull from — the cluster-facing
        address, unchanged by any of this — but the control node's own Docker
        refuses to push to a plain-HTTP registry unless the address is
        loopback (``127.0.0.0/8``, Docker's own insecure-registry default).
        The push always happens on this machine, so it always targets
        loopback, which :attr:`publish_binds` guarantees is listening.

        A node-hosted registry is pushed to by *that node's* skopeo, which
        does not care about TLS on any address (``--dest-tls-verify=false``)
        and which the registry, bound to the node's address only, answers
        there and nowhere else.
        """
        return self.base if self.on_node else self.loopback_base

    @property
    def loopback_base(self) -> str:
        """The name every node pulls under: loopback, through the relay."""
        return f"{LOOPBACK}:{self.port}"

    @property
    def publish_binds(self) -> list[str]:
        """Every ``-p`` argument the container needs.

        The cluster-facing bind is what nodes reach; loopback is what this
        host's own push (:attr:`push_base`) reaches. Both name the same
        container port, so Docker is asked to publish it twice rather than on
        every interface — the registry is still for the LAN and loopback,
        nothing broader.
        """
        binds = [self.publish]
        if self.on_node:
            # Host networking on the node (RunContainer publishes no ports), so
            # the registry binds exactly this address itself.
            return binds
        loopback = f"{LOOPBACK}:{self.port}:{INTERNAL_PORT}"
        if loopback not in binds:
            binds.append(loopback)
        return binds

    @property
    def is_proxy(self) -> bool:
        return self.mode == MODE_PROXY


def cluster_address() -> str:
    """The address workers reach the control node on.

    Discovery is best effort; loopback is the honest answer when nothing else
    is known, and a single-node cluster works with it.
    """
    from spark_pulse import tools

    try:
        found = tools.discovery.detect_local_ip()
    except Exception as exc:  # pragma: no cover — discovery is best effort
        logger.debug("could not detect the cluster-facing address: %s", exc)
        found = None
    return str(found or "127.0.0.1")


def default_host() -> str:
    """Where the registry runs when nothing says (#288).

    ``control`` when this machine has an agent of its own, ``off`` when it has
    none (#279) and in HA mode (#283), where ``control`` would mean whichever
    replica leads now, a machine that moves.
    """
    from spark_pulse import cluster

    if not config.control_agent_enabled or cluster.ha_configured():
        return HOST_OFF
    return HOST_CONTROL


#: host id -> (monotonic time, record): an admitted node record read a moment
#: ago. ``load_settings`` runs on hot paths (every status and pre-flight call)
#: and each read of the node registry is a database round trip; a node that
#: changes is seen within :data:`_HOST_NODE_TTL`. Only a record that was found
#: is kept, so a node registered a moment after a miss is seen at once.
_host_nodes: dict[str, tuple[float, Any]] = {}
_HOST_NODE_TTL = 2.0


#: Bumped (under :data:`_host_nodes_lock`) whenever the memory is dropped. A read
#: remembers its answer only if the generation it started under is still
#: current, so a read taken before a commit cannot be remembered after the
#: write's drop. This is a counter rather than the registry's mutation lock:
#: holding that lock across a database read stalled every registry write behind
#: a slow read (#442).
_host_nodes_generation = 0
_host_nodes_lock = threading.Lock()


def _forget_host_nodes() -> None:
    """Drop the remembered node records (tests, and a change that must show now)."""
    global _host_nodes_generation
    with _host_nodes_lock:
        _host_nodes_generation += 1
        _host_nodes.clear()


def _host_node(host: str) -> Any:
    """The registered node record ``host`` names, or None."""
    from spark_pulse import tools

    now = time.monotonic()
    kept = _host_nodes.get(host)
    if kept is not None and now - kept[0] < _HOST_NODE_TTL:
        return kept[1]
    # The read takes no lock. A registry write drops this memory on leaving its
    # transaction (after its commit) and bumps the generation, so an answer read
    # before that drop is never remembered after it. In HA a deny on another
    # replica is still seen up to _HOST_NODE_TTL late; that is accepted.
    with _host_nodes_lock:
        generation = _host_nodes_generation
    try:
        record = tools.node_registry.get_node(host)
    except Exception as exc:  # pragma: no cover - the registry is best effort
        logger.debug("could not read node %s: %s", host, exc)
        return None
    if record is None:
        return None
    # A node awaiting approval, or an inert control row, hosts nothing.
    if not tools.node_registry.admitted_of([record]):
        return None
    with _host_nodes_lock:
        if generation == _host_nodes_generation:
            _host_nodes[host] = (time.monotonic(), record)
    return record


def resolve_host(raw: Any = None) -> str:
    """``control``, ``off`` or a node id, from the setting or its default.

    The id of the control plane's own node record is ``control``: one machine,
    one name for it.
    """
    value = raw if raw is not None else config.image_registry.get("host")
    value = str(value or "").strip()
    if not value:
        return default_host()
    if value in (HOST_CONTROL, HOST_OFF):
        return value
    record = _host_node(value)
    if record is not None and getattr(record, "is_control_plane", False):
        return HOST_CONTROL
    return value


def host_problem(host: str) -> str:
    """Why ``host`` cannot hold a registry, or "" when it can."""
    if host in (HOST_CONTROL, HOST_OFF):
        return ""
    record = _host_node(host)
    if record is None:
        return f"{host!r} is not a registered node"
    if not getattr(record, "address", ""):
        return f"node {host!r} has no address yet, so it has no agent to ask"
    return ""


def host_warning(host: str | None = None) -> str:
    """The note to show beside ``control`` under HA, where it follows the leader."""
    from spark_pulse import cluster

    host = host or resolve_host()
    if host == HOST_CONTROL and cluster.ha_configured():
        return (
            "the registry runs on whichever replica leads, so it moves with a "
            "failover and is re-seeded there; off or a named node stays put"
        )
    return ""


def load_settings(overrides: dict[str, Any] | None = None) -> RegistrySettings:
    """Registry settings from ``config.yaml``/``settings.json``, plus overrides."""
    data: dict[str, Any] = {}
    try:
        data.update(config.image_registry or {})
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("could not read image_registry settings: %s", exc)
    data.update(overrides or {})

    mode = str(data.get("mode") or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        logger.warning("unknown registry mode %r; using %s", mode, DEFAULT_MODE)
        mode = DEFAULT_MODE
    host = resolve_host(data.get("host"))
    on_node = host not in (HOST_CONTROL, HOST_OFF)
    host_address = ""
    if on_node:
        host_address = str(getattr(_host_node(host), "address", "") or "")
    configured = str(data.get("address") or "").strip()
    if on_node:
        # The container binds the hosting node's own address, so an address
        # worked out on the control side (the override, or the control node's
        # own) could only disagree with it.
        if configured and configured != host_address:
            logger.warning(
                "image_registry.address %s is ignored: the registry runs on node "
                "%s and binds %s",
                configured,
                host,
                host_address,
            )
        address = host_address or cluster_address()
    else:
        address = configured or cluster_address()
    data_dir = str(data.get("data_dir") or "").strip()
    if not data_dir:
        data_dir = NODE_DATA_VOLUME if on_node else str(_default_data_dir())
    return RegistrySettings(
        mode=mode,
        address=address,
        port=int(data.get("port") or DEFAULT_PORT),
        image=str(data.get("image") or REGISTRY_IMAGE),
        container_name=str(data.get("container_name") or CONTAINER_NAME),
        data_dir=data_dir,
        upstream=str(data.get("upstream") or DEFAULT_UPSTREAM),
        ttl=str(data.get("ttl") or PROXY_TTL_NEVER),
        host=host,
        host_address=host_address,
    )


def upstream_credentials() -> tuple[str, str]:
    """The upstream credential, **which stays on this machine**.

    Read only to authenticate the control node's own fetch (``skopeo
    --src-creds`` or the proxy's remote login). Nothing in this module puts it
    into a command that runs on another node, and nothing hands it to the API.
    """
    try:
        user = config.get_secret(UPSTREAM_USER_SECRET)
        password = config.get_secret(UPSTREAM_PASSWORD_SECRET)
    except Exception as exc:  # pragma: no cover — defensive
        logger.debug("could not read registry credentials: %s", exc)
        return "", ""
    return str(user or ""), str(password or "")


# ── The three-field reference ────────────────────────────────────────────────


def repository_path(repository: str) -> str:
    """The path part of ``repository``, with any registry host removed.

    ``ghcr.io/owner/repo`` -> ``owner/repo``. The host is what changes per
    node; the path and the digest do not, which is why they are stored apart.
    """
    repository = (repository or "").strip().strip("/")
    if not repository:
        return ""
    head, sep, tail = repository.partition("/")
    if sep and ("." in head or ":" in head or head == "localhost"):
        return tail
    return repository


def registry_host(repository: str) -> str:
    """The registry host in ``repository``, or "" for a bare path."""
    head, sep, _ = (repository or "").strip().partition("/")
    if sep and ("." in head or ":" in head or head == "localhost"):
        return head
    return ""


@dataclass(frozen=True, slots=True)
class ImageLocation:
    """An image as three fields rather than one opaque reference.

    A node that pulled from the control node records
    ``<control>:5000/owner/repo@sha256:D`` while the control node knows it as
    ``ghcr.io/owner/repo@sha256:D``. Same content, same digest, different host
    — so the host is a field and the reference is composed per node.
    """

    registry_base: str
    repository: str
    digest: str

    def reference(self, registry_base: str = "") -> str:
        """The pull reference for ``registry_base`` (default: this one's)."""
        base = (registry_base or self.registry_base or "").strip().strip("/")
        name = f"{base}/{self.repository}" if base else self.repository
        return f"{name}@{self.digest}" if self.digest else name

    def to_dict(self) -> dict[str, str]:
        return {
            "registry_base": self.registry_base,
            "repository": self.repository,
            "digest": self.digest,
        }


def is_digest(value: str) -> bool:
    """Whether ``value`` is a content digest rather than a tag."""
    return bool(_DIGEST_RE.match((value or "").strip()))


def location_for(ref: str, digest: str = "") -> ImageLocation:
    """The three-field location of ``ref``, preferring an explicit ``digest``."""
    repository, reference = split_ref(ref)
    resolved = (digest or "").strip() or (reference if is_digest(reference) else "")
    return ImageLocation(
        registry_base=registry_host(repository),
        repository=repository_path(repository),
        digest=resolved,
    )


def pull_reference(ref: str, digest: str = "", registry_base: str = "") -> str:
    """Compose the reference a node at ``registry_base`` should pull.

    With no base and no digest this is ``ref`` unchanged, so a caller can use
    it unconditionally.
    """
    location = location_for(ref, digest)
    if not location.digest:
        if not registry_base:
            return ref
        return f"{registry_base}/{location.repository}:{split_ref(ref)[1]}"
    return location.reference(registry_base)


def seed_tag(digest: str, reference: str = "") -> str:
    """The tag the seeded copy carries in the local registry.

    A registry cannot be pushed to by digest, so a digest-pinned source needs
    a tag; ``sha256-<hex>`` is the conventional spelling and stays stable, so
    re-seeding overwrites rather than accumulating.
    """
    if reference and not is_digest(reference):
        return reference
    algo, _, hexpart = (digest or reference or "").partition(":")
    return f"{algo}-{hexpart}" if hexpart else "seeded"


# ── Running Docker on a node, through its agent ─────────────────────────────


#: The runner's answer to ``docker start`` on a node (see :func:`start`).
NO_START_ON_A_NODE = "docker start is not offered on a node"


class AgentRunner:
    """A :class:`CommandRunner` that carries out the registry's Docker verbs
    on a node, through that node's agent (#288).

    The registry code speaks argv, and on the control node an argv is a local
    process. On a node nothing is run locally and nothing is sent as a shell
    line: each of the few verbs this module issues is mapped onto the agent's
    typed container operations, and anything else is refused. The mapping is
    deliberately small:

    * ``docker ps`` is the container's status, with the ``Ports`` column
      stood in for by the expected binds while the agent says it is running,
      since a container on host networking publishes nothing for Docker to
      list.
    * ``docker start`` removes a stopped container, so the caller's next step
      recreates it; the blobs are in a volume and survive. The agent has no
      "start a stopped container" operation, and recreating is what ``start``
      already does when a container is not serving.
    * ``docker rm -f`` is a stop-and-remove.
    * ``docker run`` of the registry image starts it on host networking, bound
      to the node's address by ``REGISTRY_HTTP_ADDR``; ``docker run`` of the
      skopeo image runs one copy to completion and returns its exit and log.
    * ``skopeo`` itself is not on the node, and ``docker pull``/``tag``/``push``
      are not offered: the copy is skopeo's, as a container, or nothing.

    The upstream credential is never sent: a ``--src-creds`` argument is
    refused here, because it would put the credential in a command line on a
    machine that is not this one.
    """

    def __init__(self, settings: RegistrySettings, service: Any | None = None):
        self.settings = settings
        self._service = service

    @property
    def service(self) -> Any:
        if self._service is None:
            from spark_pulse.tools import node_service

            node = node_service.node_for(self.settings.host_address)
            self._service = node_service.service_for(node)
        return self._service

    def __call__(self, argv: list[str], timeout: int = 120) -> CommandResult:
        try:
            return self._dispatch(list(argv), timeout)
        except (OSError, RuntimeError, LookupError) as exc:
            return CommandResult(1, "", str(exc))

    def _dispatch(self, argv: list[str], timeout: int) -> CommandResult:
        if not argv or argv[0] != "docker":
            return CommandResult(127, "", f"{argv[0] if argv else ''}: not on a node")
        verb = argv[1] if len(argv) > 1 else ""
        if verb == "ps":
            return self._ps(argv)
        if verb == "start":
            # A node's agent has no start verb. Answer so, distinctly: removing
            # the container is not what a start means, so it is not done here;
            # `start()` replaces the container itself on a node.
            return CommandResult(1, "", NO_START_ON_A_NODE)
        if verb == "rm":
            self.service.stop_container(argv[-1])
            return CommandResult(0, argv[-1] + "\n", "")
        if verb == "run" and SKOPEO_IMAGE in argv:
            return self._skopeo(argv, timeout)
        if verb == "run":
            return self._run_registry(argv)
        return CommandResult(
            1, "", f"docker {verb} is not offered on a node; skopeo copies the image"
        )

    def _ps(self, argv: list[str]) -> CommandResult:
        flt = next((a for a in argv if a.startswith("name=^")), "")
        name = flt[len("name=^") :].rstrip("$")
        status = self.service.get_container_status(name)
        state = str(status.get("status") or "")
        if state == "missing":
            return CommandResult(0, "", "")
        if state == "unknown":
            return CommandResult(
                1, "", str(status.get("error") or "the node's daemon did not answer")
            )
        # What the node's own agent says is the truth: running is serving.
        # With host networking there are no published ports to read, and a
        # failed connect from here (a blip, a firewall on the control plane's
        # side) is no reason to recreate a container the node reports up. The
        # keep-alive probes the address separately and acts only on repeated
        # failures (:func:`keep_running`).
        running = state == "running"
        ports = ""
        if running:
            ports = ", ".join(
                f"{bind.rsplit(':', 1)[0]}->{INTERNAL_PORT}/tcp"
                for bind in self.settings.publish_binds
            )
        record = {"Names": name, "State": state, "Status": state, "Ports": ports}
        return CommandResult(0, json.dumps(record) + "\n", "")

    def _run_registry(self, argv: list[str]) -> CommandResult:
        from spark_pulse.tools.docker import ContainerMetadata

        name = argv[argv.index("--name") + 1]
        env: dict[str, str] = {}
        mounts: dict[str, str] = {}
        for i, arg in enumerate(argv):
            if arg == "-e":
                key, _, value = argv[i + 1].partition("=")
                env[key] = value
            elif arg == "-v":
                host, _, inner = argv[i + 1].partition(":")
                mounts[host] = inner
        self.service.run_container(
            argv[-1],
            name,
            env,
            ContainerMetadata(mode="registry", privileged=False),
            privileged=False,
            mounts=mounts,
            network_host=True,
            entrypoint_clear=False,
            auto_remove=False,
            shm_size_gb=0.064,
        )
        return CommandResult(0, name + "\n", "")

    def _skopeo(self, argv: list[str], timeout: int) -> CommandResult:
        import time
        import uuid

        from spark_pulse.tools.docker import ContainerMetadata

        tail = argv[argv.index(SKOPEO_IMAGE) + 1 :]
        # The stored upstream credential stays on the control plane: it would
        # sit in a command line on another machine. Public images need none,
        # so the copy is tried without it and a failure says why it may be
        # one a private image causes.
        withheld = "--src-creds" in tail
        if withheld:
            at = tail.index("--src-creds")
            tail = tail[:at] + tail[at + 2 :]
        name = f"spark-pulse-skopeo-{uuid.uuid4().hex[:8]}"
        self.service.run_container(
            SKOPEO_IMAGE,
            name,
            {},
            ContainerMetadata(mode="registry-seed", privileged=False),
            privileged=False,
            network_host=True,
            entrypoint_clear=False,
            auto_remove=False,
            command=tail,
            shm_size_gb=0.064,
        )
        deadline = time.monotonic() + timeout
        state: dict[str, Any] = {}
        phase = ""

        def _logs() -> str:
            try:
                return self.service.get_logs(name, tail=40) or ""
            except (OSError, RuntimeError):
                return ""

        try:
            while time.monotonic() < deadline:
                status = self.service.get_container_status(name)
                state = status.get("state") or {}
                phase = str(status.get("status") or "")
                if phase in ("exited", "dead", "missing"):
                    break
                time.sleep(2)
            else:
                return CommandResult(
                    124, "", f"skopeo did not finish in {timeout}s\n{_logs()}".strip()
                )
            logs = _logs()
        finally:
            self.service.stop_container(name)
        code = state.get("ExitCode")
        if phase == "missing" or code is None:
            # No exit code is not success: the container vanished or the node
            # did not say how it ended.
            return CommandResult(
                1,
                "",
                f"skopeo's container {phase or 'ended'} without an exit code\n{logs}".strip(),
            )
        code = int(code)
        if code == 0:
            return CommandResult(0, logs, "")
        note = (
            "\n(tried without the stored upstream credential, which stays on the "
            "control plane; an image that needs one cannot be seeded onto a node)"
            if withheld
            else ""
        )
        return CommandResult(code, "", logs + note)


def _runner(
    settings: RegistrySettings, runner: CommandRunner | None
) -> CommandRunner | None:
    """The runner a call uses: the caller's, else the node's agent for a
    node-hosted registry, else None (the local default)."""
    if runner is not None or not settings.on_node:
        return runner
    return AgentRunner(settings)


# ── Container lifecycle ──────────────────────────────────────────────────────


def _inspect_container(
    settings: RegistrySettings, runner: CommandRunner | None
) -> dict[str, Any] | None:
    """The registry container's record, or None when it does not exist."""
    result = _run(runner)(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"name=^{settings.container_name}$",
            "--format",
            "{{json .}}",
        ],
        30,
    )
    if not result.ok:
        raise RegistryError(f"could not query the registry container: {result.message}")
    for line in (result.stdout or "").strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            continue
    return None


def _is_running(record: dict[str, Any] | None) -> bool:
    if not record:
        return False
    state = str(record.get("State") or record.get("Status") or "").lower()
    return state.startswith("running") or state.startswith("up")


_PUBLISHED = re.compile(r"(\[[^\]]*\]|[0-9.]+):(\d+)->")


def _published(record: dict[str, Any] | None) -> set[str]:
    """Every ``host:port`` the container is actually published on.

    Read from ``docker ps``'s ``Ports`` column
    (``127.0.0.1:5000->5000/tcp, 192.168.1.5:5000->5000/tcp``), which is what
    the daemon holds now rather than what the container was created asking
    for.
    """
    ports = str((record or {}).get("Ports") or "")
    return {f"{host}:{port}" for host, port in _PUBLISHED.findall(ports)}


def _expected(settings: RegistrySettings) -> set[str]:
    """The ``host:port`` pairs :attr:`RegistrySettings.publish_binds` asks for."""
    return {bind.rsplit(":", 1)[0] for bind in settings.publish_binds}


def _serving(record: dict[str, Any] | None, settings: RegistrySettings) -> bool:
    """Running *and* published where nodes and this host's push look for it.

    A running container is not a registry anyone can reach. Seen on the
    two-node cluster: the container was created bound to the control node's
    Wi-Fi address, the machine rebooted, and it came back up publishing no
    port at all — while this module, asking only whether it ran, reported it
    up and every push to it was refused. The control node's address also
    moves (a wired link appeared and became the route to the peer), and a
    container bound to the old one is just as unreachable on the new one.
    """
    return _is_running(record) and _expected(settings) <= _published(record)


def _env_args(settings: RegistrySettings) -> list[str]:
    """Registry environment: proxying, TTL and deletion."""
    # Published ports reach the registry inside its own network namespace; on
    # a node it shares the host's, so the address it listens on is the bind.
    listen = (
        f"{settings.address}:{settings.port}"
        if settings.on_node
        else f"0.0.0.0:{INTERNAL_PORT}"
    )
    env = [
        "-e",
        f"REGISTRY_HTTP_ADDR={listen}",
        "-e",
        "REGISTRY_STORAGE_DELETE_ENABLED=true",
    ]
    if not settings.is_proxy:
        return env
    user, password = upstream_credentials()
    env += [
        "-e",
        f"REGISTRY_PROXY_REMOTEURL={settings.upstream}",
        # Never expire: a blob evicted mid-cluster is the sharp edge that keeps
        # proxy mode off the default path.
        "-e",
        f"REGISTRY_PROXY_TTL={settings.ttl}",
    ]
    if user:
        env += ["-e", f"REGISTRY_PROXY_USERNAME={user}"]
    if password:
        env += ["-e", f"REGISTRY_PROXY_PASSWORD={password}"]
    return env


#: Why the registry and image sync are off in a control-only deployment.
CONTROL_ONLY_REASON = (
    "control-only: this control plane runs no Docker of its own, so it keeps no "
    "image registry; nodes pull images from upstream"
)


#: Why no registry is kept when ``image_registry.host`` is ``off`` (#288).
OFF_REASON = (
    "registry placement is off: no image registry is kept, and every node pulls "
    "images from upstream"
)


def unavailable_reason() -> str:
    """Why the registry cannot run, or "" when it can (#279, #288).

    A registry on a node needs nothing of this machine, so a control-only plane
    can still have one; ``off`` keeps none, and so does the default of a plane
    with no Docker of its own.
    """
    host = resolve_host()
    if host == HOST_OFF:
        return CONTROL_ONLY_REASON if not config.control_agent_enabled else OFF_REASON
    if host == HOST_CONTROL:
        return "" if config.control_agent_enabled else CONTROL_ONLY_REASON
    problem = host_problem(host)
    return f"registry host: {problem}" if problem else ""


def reason_code(reason: str) -> str:
    if reason == OFF_REASON:
        return "off"
    if reason == CONTROL_ONLY_REASON:
        return "control_only"
    return "host_unavailable"


def status(
    settings: RegistrySettings | None = None,
    runner: CommandRunner | None = None,
    inspect: bool | None = None,
) -> dict[str, Any]:
    """What the registry is, where it listens, and whether it is up.

    ``inspect`` says whether to ask Docker about the container. By default it
    does, except in control-only, where there is no Docker to ask; ``stop``
    asks anyway, to remove a container an earlier run left.
    """
    settings = settings or load_settings()
    runner = _runner(settings, runner)
    reason = unavailable_reason()
    if reason and not inspect:
        # Control-only has no Docker to ask unless the caller says so.
        record, error = None, None
    else:
        try:
            record = _inspect_container(settings, runner)
            error = None
        except RegistryError as exc:
            record, error = None, str(exc)
    user, password = upstream_credentials()
    serving = _serving(record, settings)
    if error is None and _is_running(record) and not serving:
        error = (
            f"the registry container is up but not published on "
            f"{', '.join(sorted(_expected(settings) - _published(record)))}; "
            "starting it again recreates it with the right bindings"
        )
    out = {
        "host": settings.host,
        "host_address": settings.host_address,
        "host_warning": host_warning(settings.host),
        "mode": settings.mode,
        "default_mode": DEFAULT_MODE,
        # Reachable, not merely up: see `_serving`.
        "running": serving,
        "container_running": _is_running(record),
        "published": sorted(_published(record)),
        "exists": record is not None,
        "container": settings.container_name,
        "image": settings.image,
        "address": settings.address,
        "port": settings.port,
        "base": settings.base,
        "url": settings.url,
        "data_dir": settings.data_dir,
        "upstream": settings.upstream if settings.is_proxy else "",
        "proxy_ttl": settings.ttl if settings.is_proxy else "",
        # The whole point of the arrangement, stated where the API can see it.
        "nodes_need_credentials": False,
        "credentials_on_control_node": bool(user or password),
        "error": error,
    }
    if reason:
        # Control-only: nothing here serves, whatever a leftover container
        # says. The container is still inspected (`exists`, `container_running`)
        # so it can be seen and stopped; what cannot apply is null.
        out.update(
            available=False,
            reason_code=reason_code(reason),
            reason=reason,
            running=False,
            error=None,  # reason_code says it; this is not a failure
            address=None,
            port=None,
            base=None,
            url=None,
            upstream="",
            proxy_ttl="",
        )
    return out


@_serialised
def start(
    settings: RegistrySettings | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Start the registry, idempotently.

    Serving is success. Present but stopped is started in place. A container
    that is up — or comes up — without the bindings it needs is recreated:
    the blobs live in ``data_dir`` on the host, so nothing seeded is lost,
    and a ``docker start`` cannot change what a container is published on.
    """
    settings = settings or load_settings()
    runner = _runner(settings, runner)
    run = _run(runner)
    record = _inspect_container(settings, runner)
    if _serving(record, settings):
        return status(settings, runner)
    if record is not None and not _is_running(record):
        result = run(["docker", "start", settings.container_name], 60)
        if not result.ok and not settings.on_node:
            raise RegistryError(
                f"could not start the registry container: {result.message}"
            )
        # The status is read again and anything not serving is recreated
        # below, never assumed started. On a node any failed start (no start
        # verb, an agent that did not answer) is "look again": the stopped
        # container is removed there and created afresh, and only a registry
        # that still does not serve after that is an error.
        record = _inspect_container(settings, runner)
        if _serving(record, settings):
            return status(settings, runner)
    if record is not None:
        logger.warning(
            "registry container %s is published on %s, not %s; recreating it",
            settings.container_name,
            ", ".join(sorted(_published(record))) or "nothing",
            ", ".join(sorted(_expected(settings))),
        )
        result = run(["docker", "rm", "-f", settings.container_name], 120)
        if not result.ok:
            # An agent that flapped, or a container already gone: look again.
            # Only one still there is a failure.
            if not settings.on_node or _inspect_container(settings, runner):
                raise RegistryError(
                    f"could not replace the registry container: {result.message}"
                )

    if settings.on_node:
        # On a node the data is a named volume (or a path the operator chose)
        # that the node's Docker makes; there is nothing to create here.
        publish_args = ["--network", "host"]
        data_source = settings.data_dir
    else:
        Path(settings.data_dir).expanduser().mkdir(parents=True, exist_ok=True)
        publish_args = []
        for bind in settings.publish_binds:
            publish_args += ["-p", bind]
        data_source = str(Path(settings.data_dir).expanduser())
    argv = [
        "docker",
        "run",
        "-d",
        "--restart",
        "unless-stopped",
        "--name",
        settings.container_name,
        # Bound to the cluster-facing address, plus loopback: the registry is
        # for the LAN and for this host's own push (see `push_base`), not for
        # anything that can reach any other interface.
        *publish_args,
        "-v",
        f"{data_source}:/var/lib/registry",
        *_env_args(settings),
        settings.image,
    ]
    result = run(argv, 300)
    if not result.ok:
        raise RegistryError(f"could not start the registry: {result.message}")
    return status(settings, runner)


@_serialised
def stop(
    settings: RegistrySettings | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Stop and remove the registry container, idempotently."""
    settings = settings or load_settings()
    runner = _runner(settings, runner)
    if unavailable_reason() and runner is None and not shutil.which("docker"):
        # Control-only with no Docker CLI: there is no container to remove.
        return status(settings, runner)
    try:
        record = _inspect_container(settings, runner)
    except RegistryError:
        if unavailable_reason():
            # Control-only: a daemon that is down or closed to us is no container.
            return status(settings, runner)
        raise
    if record is None:
        return status(settings, runner, inspect=True)
    result = _run(runner)(["docker", "rm", "-f", settings.container_name], 120)
    if not result.ok:
        raise RegistryError(f"could not stop the registry: {result.message}")
    return status(settings, runner, inspect=True)


@_serialised
def ensure_running(
    settings: RegistrySettings | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Start the registry unless it is already up."""
    settings = settings or load_settings()
    runner = _runner(settings, runner)
    state = status(settings, runner)
    if state.get("running"):
        return state
    # `start` both starts a stopped container and replaces one that is up
    # without the bindings it needs; `running` is false in either case.
    return start(settings, runner)


# ── Digest verification ──────────────────────────────────────────────────────


def manifest_digest(
    repository: str,
    reference: str,
    settings: RegistrySettings | None = None,
    http: HeadRequest | None = None,
) -> str:
    """The digest the local registry reports for ``repository:reference``.

    This is the registry's own answer (``Docker-Content-Digest``), not
    something we recomputed, so comparing it to the advertised digest is a
    real end-to-end check of the copy.
    """
    settings = settings or load_settings()
    head = http or httpx_head
    url = f"{settings.url}/v2/{repository}/manifests/{reference}"
    code, headers = head(url, {"Accept": ACCEPT_MANIFESTS}, 60)
    if code == 404:
        return ""
    if code >= 400:
        raise RegistryError(f"registry returned {code} for {repository}:{reference}")
    return str(headers.get("docker-content-digest") or "").strip()


# ── Seeding ──────────────────────────────────────────────────────────────────


#: skopeo's own image, run over the local Docker when the binary is absent.
#: Multi-arch (arm64 included), and the same ``copy --all --preserve-digests``
#: as the binary — so a control node needs nothing installed to seed exactly.
SKOPEO_IMAGE = "quay.io/skopeo/stable:latest"

#: Running it: host networking, because the destination is this host's
#: loopback registry.
SKOPEO_CONTAINER = ["docker", "run", "--rm", "--network", "host", SKOPEO_IMAGE]


def _skopeo_available(runner: CommandRunner | None) -> bool:
    return _run(runner)(["skopeo", "--version"], 30).ok


def _copy_with_skopeo(
    ref: str,
    destination: str,
    runner: CommandRunner | None,
    timeout: int,
    skopeo: list[str] | None = None,
) -> None:
    """``skopeo copy --all --preserve-digests`` — every hop byte-identical.

    ``--all`` carries the whole index (every architecture) rather than one
    manifest, and ``--preserve-digests`` refuses the copy outright rather than
    re-encoding anything, which is what makes the destination digest equal to
    the source one instead of merely similar.

    ``skopeo`` is the command that runs it: the binary, or
    :data:`SKOPEO_CONTAINER` on a host without one.
    """
    argv = [
        *(skopeo or ["skopeo"]),
        "copy",
        "--all",
        "--preserve-digests",
        # The local registry speaks plain HTTP on the LAN.
        "--dest-tls-verify=false",
    ]
    user, password = upstream_credentials()
    if user or password:
        # Control node only: this authenticates *our* fetch from upstream.
        argv += ["--src-creds", f"{user}:{password}"]
    argv += [f"docker://{ref}", f"docker://{destination}"]
    result = _run(runner)(argv, timeout)
    if not result.ok:
        raise SeedError(f"skopeo copy of {ref} failed: {result.message}")


#: An image reference as the tools below take it: it starts with a letter or a
#: digit, so no reference reads as an option, and holds only what a registry
#: host, repository, tag and digest are made of.
_IMAGE_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*")


def check_image_ref(ref: str) -> str:
    """``ref`` when it has the form of an image reference, else ``ValueError``."""
    if not _IMAGE_REF.fullmatch(ref):
        raise ValueError(f"{ref!r} is not an image reference")
    return ref


def _copy_with_docker(
    ref: str,
    destination: str,
    runner: CommandRunner | None,
    timeout: int,
) -> None:
    """Fallback: pull on the control node, then tag and push into the registry.

    Weaker than skopeo — the daemon may re-encode a manifest it did not
    produce — which is exactly why :func:`seed` verifies the result instead of
    assuming it.
    """
    run = _run(runner)
    for argv, phase in (
        (["docker", "pull", ref], "pull"),
        (["docker", "tag", ref, destination], "tag"),
        (["docker", "push", destination], "push"),
    ):
        result = run(argv, timeout)
        if not result.ok:
            raise SeedError(f"docker {phase} of {ref} failed: {result.message}")


def seed(
    ref: str,
    digest: str = "",
    *,
    settings: RegistrySettings | None = None,
    runner: CommandRunner | None = None,
    http: HeadRequest | None = None,
    timeout: int = 3600,
) -> dict[str, Any]:
    """Place ``ref`` in the local registry with its digest intact.

    Args:
        ref: The upstream reference, tagged or digest-pinned.
        digest: What the engine index advertises for it. When given it is the
            authority the copy is checked against.
        settings: Registry settings; loaded from config when omitted.
        runner: Command seam (simulation, tests).
        http: HEAD seam for the verification (simulation, tests).
        timeout: Per-command timeout, in seconds.

    Returns:
        The three-field location plus the composed ``pull_ref`` and which tool
        did the copy.

    Raises:
        SeedError: The copy failed, or the registry reports a different digest
            than the one advertised. Never a warning: a re-digested image
            breaks every digest-pinned deploy that follows it.
    """
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("ref is required")
    ref = check_image_ref(ref)
    settings = settings or load_settings()
    reason = unavailable_reason() if runner is None else ""
    if reason:
        raise SeedError(reason)
    runner = _runner(settings, runner)
    ensure_running(settings, runner)

    repository, reference = split_ref(ref)
    path = repository_path(repository)
    if not path:
        raise ValueError(f"could not parse a repository out of {ref!r}")
    advertised = (digest or "").strip() or (reference if is_digest(reference) else "")
    tag = seed_tag(advertised, reference)
    # The push itself always targets loopback (`push_base`): it runs on this
    # host, and this host's Docker refuses a plain-HTTP registry anywhere
    # else. `settings.base` — which may be a LAN address — is only ever used
    # below to compose what a *node* pulls; the registry content is the same
    # either way, so the digest checks that follow hold regardless of which
    # host:port prefix reached it.
    destination = f"{settings.push_base}/{path}:{tag}"

    if _skopeo_available(runner):
        tool = "skopeo"
        _copy_with_skopeo(ref, destination, runner, timeout)
    else:
        # Without skopeo, `docker push` is the only other way in, and it
        # cannot carry an index: it pushes the one platform image the daemon
        # unpacked, under a new digest. Every engine image is an index (the
        # image plus its attestation), so on the cluster that fallback was
        # refused by the digest check below on every seed. skopeo's own image
        # needs nothing but the Docker this host already has.
        try:
            tool = "skopeo-container"
            _copy_with_skopeo(ref, destination, runner, timeout, SKOPEO_CONTAINER)
        except SeedError as exc:
            if settings.on_node:
                # A node offers no docker push; its skopeo's own reason is
                # the one worth reading.
                raise
            logger.warning(
                "skopeo in a container could not copy %s (%s); trying docker push",
                ref,
                exc,
            )
            tool = "docker"
            _copy_with_docker(ref, destination, runner, timeout)

    observed = manifest_digest(path, tag, settings, http)
    if not observed:
        raise SeedError(
            f"{destination} is not in the local registry after seeding {ref}"
        )
    if advertised and observed != advertised:
        raise SeedError(
            f"seeding {ref} changed its digest: the index advertises "
            f"{advertised} but {settings.base} reports {observed}"
        )
    resolved = advertised or observed

    # The deploy is by digest, so the digest-pinned form is what has to
    # resolve — a tag that happens to work is not the thing being asserted.
    by_digest = manifest_digest(path, resolved, settings, http)
    if by_digest != resolved:
        raise SeedError(
            f"{settings.base}/{path}@{resolved} does not resolve in the local "
            f"registry after seeding {ref} (got {by_digest or 'nothing'})"
        )

    location = ImageLocation(
        registry_base=settings.base, repository=path, digest=resolved
    )
    logger.info("seeded %s into %s as %s", ref, settings.base, location.reference())
    return {
        "ref": ref,
        "source": location_for(ref, resolved).to_dict(),
        **location.to_dict(),
        "pull_ref": location.reference(),
        "tag": tag,
        "tool": tool,
        "verified": True,
        # Restated per seed because it is the property the mode exists for.
        "nodes_need_credentials": False,
    }


def node_reference(
    ref: str,
    digest: str = "",
    *,
    settings: RegistrySettings | None = None,
    http: HeadRequest | None = None,
) -> str:
    """The reference a worker should pull for ``ref``.

    The seeded copy when the local registry actually holds it, and ``ref``
    unchanged when it does not — a deploy must not be rewritten to point at a
    registry with nothing in it. Any failure to ask is treated as "not there",
    because guessing wrong here fails the deploy on the node.
    """
    ref = (ref or "").strip()
    if not ref:
        return ref
    try:
        settings = settings or load_settings()
        location = location_for(ref, digest)
        if not location.repository:
            return ref
        tag = seed_tag(location.digest, split_ref(ref)[1])
        observed = manifest_digest(location.repository, tag, settings, http)
        if not observed:
            return ref
        if location.digest and observed != location.digest:
            logger.warning(
                "local registry holds %s for %s but %s was asked for; "
                "leaving the reference alone",
                observed,
                ref,
                location.digest,
            )
            return ref
        return ImageLocation(settings.base, location.repository, observed).reference()
    except Exception as exc:  # noqa: BLE001 — an unreachable registry is a no-op
        logger.debug("could not compose a registry reference for %s: %s", ref, exc)
        return ref


def loopback_reference(
    ref: str, digest: str = "", settings: RegistrySettings | None = None
) -> str:
    """What a node calls its copy of ``ref`` out of this registry.

    ``127.0.0.1:<port>/<repository>@<digest>``: a node reaches the registry
    through a loopback relay its agent opens (``PullImage.relay``), because
    Docker trusts a plain-HTTP registry on loopback and nowhere else without
    root-owned daemon configuration and a restart. The name is the same on
    every node — the control node's own push already uses it — so a deploy
    can look for the copy by name without asking where it came from.

    Empty when ``ref`` carries no digest: a copy is only ever found by the
    identity a deploy pins, never by a tag.
    """
    settings = settings or load_settings()
    location = location_for(ref, digest)
    if not location.repository or not location.digest:
        return ""
    return ImageLocation(
        settings.loopback_base, location.repository, location.digest
    ).reference()


def relay_target(settings: RegistrySettings | None = None) -> str:
    """Where a node's relay forwards to: this registry as the LAN sees it.

    Empty when the registry is only on loopback (a single-node install): a
    peer relaying to ``127.0.0.1`` would reach its own relay, not this one.
    A node-hosted registry answers on that node's address for everyone,
    the node itself and the control node included: only the relay's loopback
    name reaches it. Every node is given the one address the registry binds; a
    per-node route (a fabric address sharing a subnet with the puller, #313)
    needs the registry bound there too and is not built.
    """
    settings = settings or load_settings()
    if settings.host == HOST_OFF:
        return ""
    if settings.address.startswith("127.") or settings.address in ("", "localhost"):
        return ""
    return settings.base


def describe(
    ref: str, digest: str = "", settings: RegistrySettings | None = None
) -> dict[str, Any]:
    """The three fields and the composed reference for ``ref``, without I/O."""
    settings = settings or load_settings()
    upstream = location_for(ref, digest)
    local = ImageLocation(
        registry_base=settings.base,
        repository=upstream.repository,
        digest=upstream.digest,
    )
    return {
        "ref": ref,
        **local.to_dict(),
        "pull_ref": local.reference(),
        "upstream": upstream.to_dict(),
        "nodes_need_credentials": False,
    }


@_serialised
def converge(previous: str) -> None:
    """Move the registry after ``image_registry.host`` changed from ``previous``.

    Stops the old host's registry (the control node's frees ``127.0.0.1:<port>``
    that its relay needs; ``off`` stops whatever was there) and starts the new
    one, if there is one. Goes through the package so simulation's twin is the
    one used. Never raises: a failure is logged and the keeper tries again.
    """
    from spark_pulse import tools

    current = resolve_host()
    if previous and previous != current and previous != HOST_OFF:
        try:
            tools.registry.stop(load_settings({"host": previous}))
        except Exception as exc:  # noqa: BLE001 - the old host may be gone
            logger.warning("could not stop the registry on %s: %s", previous, exc)
    keep_running(force=True)


#: Consecutive keeper passes on which the node says the registry is up and the
#: control plane cannot connect to it, before the container is recreated.
PROBE_FAILURES_BEFORE_RECREATE = 3

_probe_failures = 0


def _answers(settings: RegistrySettings) -> bool:
    """Whether the registry accepts a TCP connection at its address."""
    import socket

    try:
        with socket.create_connection((settings.address, settings.port), timeout=3):
            return True
    except OSError:
        return False


@_serialised
def keep_running(force: bool = False) -> None:
    """Bring the configured registry back if it is down (#288).

    A registry on a node has no restart policy (the agent's ``RunContainer``
    sets none), so after a reboot nothing would bring it back. Never starts a
    registry nobody asked for: only one that already exists, or one the
    operator named with ``image_registry.host`` (``force`` is a host change
    just made, which is the same thing). A default install with no registry
    stays free of containers and pulls.

    The node's own agent decides whether it is up. A failed connect from here
    on a registry the agent reports running is counted, and the container is
    recreated only after :data:`PROBE_FAILURES_BEFORE_RECREATE` passes in a row.
    """
    global _probe_failures
    from spark_pulse import tools

    if tools.registry.unavailable_reason():
        _probe_failures = 0
        return
    explicit = force or bool(str(config.image_registry.get("host") or "").strip())
    try:
        settings = tools.registry.load_settings()
        state = tools.registry.status(settings)
        if not explicit and not state.get("exists"):
            return
        if not state.get("running"):
            _probe_failures = 0
            tools.registry.ensure_running(settings)
            return
        if not settings.on_node or _answers(settings):
            _probe_failures = 0
            return
        _probe_failures += 1
        if _probe_failures < PROBE_FAILURES_BEFORE_RECREATE:
            logger.info(
                "the registry on %s is up but %s did not answer (%d of %d)",
                settings.host,
                settings.base,
                _probe_failures,
                PROBE_FAILURES_BEFORE_RECREATE,
            )
            return
        logger.warning(
            "the registry on %s is up but %s has not answered %d times in a row; "
            "recreating it",
            settings.host,
            settings.base,
            _probe_failures,
        )
        _probe_failures = 0
        tools.registry.stop(settings)
        tools.registry.ensure_running(settings)
    except Exception as exc:  # noqa: BLE001 - reported again on the next pass
        logger.warning("could not keep the image registry running: %s", exc)


#: Seconds between keeper passes.
KEEPER_INTERVAL_SECONDS = 60.0

_keeper: tuple[threading.Thread, threading.Event] | None = None


def start_keeper() -> None:
    """Start the keep-alive on a thread of its own, never inside a sweep."""
    global _keeper
    if _keeper is not None and _keeper[0].is_alive():
        return
    stop_event = threading.Event()

    def loop() -> None:
        # Wait first: a control plane that has only just started is still
        # settling, and a registry that is up should not be disturbed by it.
        while not stop_event.wait(KEEPER_INTERVAL_SECONDS):
            try:
                keep_running()
                leadership.loop_pass("registry-keeper")
            except Exception as exc:  # noqa: BLE001 — the keeper must not die
                leadership.loop_failed("registry-keeper", exc)
                warn_once(
                    logger,
                    ("sweep", "registry-keeper"),
                    "the registry keep-alive failed: %s",
                    exc,
                )

    thread = threading.Thread(target=loop, name="registry-keeper", daemon=True)
    _keeper = (thread, stop_event)
    thread.start()


def stop_keeper() -> None:
    """Stop the keep-alive thread."""
    global _keeper
    if _keeper is not None:
        _keeper[1].set()
        _keeper = None


__all__ = [
    "ACCEPT_MANIFESTS",
    "CONTAINER_NAME",
    "DEFAULT_MODE",
    "DEFAULT_PORT",
    "DEFAULT_UPSTREAM",
    "INTERNAL_PORT",
    "LOOPBACK",
    "MODES",
    "MODE_LOCAL",
    "MODE_PROXY",
    "PROXY_TTL_NEVER",
    "REGISTRY_IMAGE",
    "CommandResult",
    "CommandRunner",
    "HeadRequest",
    "ImageLocation",
    "RegistryError",
    "RegistrySettings",
    "SeedError",
    "CONTROL_ONLY_REASON",
    "HOST_CONTROL",
    "HOST_OFF",
    "NODE_DATA_VOLUME",
    "OFF_REASON",
    "AgentRunner",
    "default_host",
    "host_problem",
    "host_warning",
    "reason_code",
    "resolve_host",
    "SKOPEO_CONTAINER",
    "SKOPEO_IMAGE",
    "cluster_address",
    "converge",
    "keep_running",
    "start_keeper",
    "stop_keeper",
    "PROBE_FAILURES_BEFORE_RECREATE",
    "describe",
    "ensure_running",
    "httpx_head",
    "is_digest",
    "load_settings",
    "location_for",
    "loopback_reference",
    "manifest_digest",
    "node_reference",
    "pull_reference",
    "registry_host",
    "relay_target",
    "repository_path",
    "seed",
    "seed_tag",
    "start",
    "status",
    "stop",
    "subprocess_runner",
    "unavailable_reason",
    "upstream_credentials",
]
