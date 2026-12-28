"""What gets copied to a node: one static binary.

**The decision, and what it replaces.** The agent used to ship as a gzipped
tar of the ``spark_pulse`` package plus every third-party module it imported —
grpcio, cryptography, the Docker SDK — run by the node's own ``python3``. That
worked exactly when one assumption held, and the assumption was written down
in this file: *"It is a DGX Spark running DGX OS, and so is every node it
enrolls: same architecture, same CPython minor version, so grpcio's and
cryptography's extension modules load."*

The assumption is false the moment the control plane is not itself a Spark. A
bundle built on a developer's Mac shipped ``cygrpc.cpython-314-darwin.so`` to
an aarch64 Linux node running CPython 3.12: wrong operating system, wrong
interpreter, and it could not load for either reason. The documented escape
hatch did not escape either — without the vendored runtime the node needs
grpcio, cryptography and the Docker SDK already installed, which means pip and
a network, which is precisely what an air-gapped fabric does not have.

So the agent is a single statically linked binary now, built for the *node's*
platform rather than assembled out of the control plane's environment. 3.5 MB
against 18 MB compressed, no interpreter, no shared objects, no matching of
anything. It runs on a machine with nothing on it but a kernel.

**Where the binary comes from.** ``scripts/build-agent.sh``, which builds it in
a container so the result does not depend on what is installed on the machine
that ran it. The bundle refuses to build without one rather than shipping
something that cannot run, and says which command produces it.

**Upgrades and version skew are unchanged.** The directory is named for the
version and a digest of its contents and ``current`` is a symlink, so
installing a newer agent writes a new directory and flips the symlink; the
previous bytes stay on disk and a rollback is one ``ln -sfn``. The identity
directory is outside the install root entirely, so neither an upgrade nor an
uninstall touches it.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path

from spark_pulse.version import __version__

logger = logging.getLogger(__name__)

__all__ = [
    "AgentBundle",
    "DEFAULT_TARGET",
    "MissingAgentBinary",
    "ALL_TARGETS",
    "known_target",
    "DARWIN_TARGETS",
    "TARGETS",
    "VERIFY_COMMAND",
    "bundle_binary",
    "agent_binary",
    "is_current",
    "target_for_machine",
    "target_for_platform",
    "binary_dir",
    "host_binary",
    "host_target",
    "build_bundle",
    "HELPER_PROTOCOL_VERSION",
    "HELPER_TARGETS",
    "helper_target_for_agent_target",
    "helper_binary",
    "HelperSignatureError",
    "verify_packaged_helpers",
    "helper_signatures",
    "helper_digests",
    "is_helper_current",
]

#: The platform every DGX Spark is. musl rather than gnu so the binary carries
#: its own libc and cannot be broken by the node's.
DEFAULT_TARGET = "aarch64-unknown-linux-musl"

#: Every Linux target a release ships, by the architecture ``uname -m`` names (#170).
#: aarch64 is the Spark; x86_64 is a workstation with a discrete GPU, as a
#: node or as the control plane itself.
TARGETS = {
    "aarch64": "aarch64-unknown-linux-musl",
    "x86_64": "x86_64-unknown-linux-musl",
}

#: The Mac's target (#516), by the same names. Apple Silicon only.
DARWIN_TARGETS = {"aarch64": "aarch64-apple-darwin"}

#: Every target an agent can be packaged for. Whether this control plane has the
#: binary is :func:`agent_binary`'s to say.
ALL_TARGETS = (*TARGETS.values(), *DARWIN_TARGETS.values())

#: Other spellings of the same two architectures: ``arm64`` is what macOS and
#: Debian call aarch64, and ``amd64`` is OCI's and Debian's x86_64.
_MACHINE_ALIASES = {"arm64": "aarch64", "amd64": "x86_64"}


#: The glibc helper's targets (#247), by the same architecture names. The
#: helper is gnu rather than musl because NVML is ``dlopen``ed and a static
#: musl binary has no dynamic loader.
HELPER_TARGETS = {
    "aarch64": "aarch64-unknown-linux-gnu",
    "x86_64": "x86_64-unknown-linux-gnu",
}

#: The helper protocol version the manifest records. Mirrored by
#: ``PROTOCOL_VERSION`` in ``helper/src/lib.rs``; bumped when the agent and
#: helper stop being able to talk to each other (#248).
HELPER_PROTOCOL_VERSION = 1

#: Files built beside a helper binary that are not binaries.
HELPER_SIDECARS = (".version", ".sig", ".cert")


def known_target(target: str) -> str:
    """The table's own string for ``target``, or ``""`` when it is none of the
    targets a release ships. Everything that names a file after a target takes
    this, so no caller's text reaches a file name. Pure."""
    for known in ALL_TARGETS:
        if known == target:
            return known
    return ""


def helper_target_for_agent_target(target: str) -> str:
    """The helper's triple for an agent bundle target, empty for an
    architecture the helper is not built for. Pure."""
    arch, _, rest = target.partition("-")
    # A Mac's helper is built for the agent's own triple (#532).
    if target in DARWIN_TARGETS.values():
        return known_target(target)
    return HELPER_TARGETS.get(arch, "") if "-linux-" in f"-{rest}" else ""


def target_for_machine(machine: str, system: str = "Linux") -> str:
    """The bundle target for a node whose ``uname -m`` is ``machine`` and whose
    ``uname -s`` is ``system``: an Apple Silicon Mac and a Debian Spark can both
    say ``arm64``.

    Empty for an architecture no release ships, which the caller reports
    rather than replacing with the Spark's target: a binary for the wrong
    architecture installs and then cannot execute. Pure.
    """
    table = {"Linux": TARGETS, "Darwin": DARWIN_TARGETS}.get(system, {})
    return table.get(_MACHINE_ALIASES.get(machine, machine), "")


def target_for_platform(platform: str) -> str:
    """The bundle target for a platform the agent reports (``linux/arm64``,
    ``darwin/arm64``).

    Empty when the platform is unknown (an older agent says nothing) or not
    one a release ships. Pure.
    """
    os_name, _, arch = platform.partition("/")
    system = {"linux": "Linux", "darwin": "Darwin"}.get(os_name, "")
    return target_for_machine(arch.partition("/")[0], system)


#: Where a built binary is looked for. Package data, so a wheel can carry one;
#: gitignored, because a build artifact does not belong in the source tree.
def binary_dir() -> Path:
    return Path(__file__).resolve().parent / "bin"


class HelperSignatureError(RuntimeError):
    """The helper's ``.sig``/``.cert`` do not verify against the bytes being
    packed (a stale signature beside a rebuilt binary, say). Shipping it would
    have a node refuse the update at the other end; the build fails instead."""


def verify_packaged_helpers(roots: list[bytes] | None = None) -> list[str]:
    """Verify every signed helper in the packaged binary directory: the guard the
    release runs before the wheel is built (``scripts/release.sh``). Returns the
    names checked; raises :class:`HelperSignatureError` on a mismatch, on a
    signature without its certificate (or the reverse), and on a malformed
    roots file. With no roots to check against, only the structure is."""
    found = []
    trust_roots = _trust_roots() if roots is None else roots
    directory = binary_dir()
    if not directory.is_dir():
        return found
    for binary in sorted(directory.glob("spark-pulse-helper-*")):
        if binary.suffix in HELPER_SIDECARS or not binary.is_file():
            continue
        sig, cert = Path(f"{binary}.sig"), Path(f"{binary}.cert")
        if sig.is_file() != cert.is_file():
            raise HelperSignatureError(
                f"{binary.name} has only one of its .sig and .cert"
            )
        if not sig.is_file():
            continue
        triple = binary.name.removeprefix("spark-pulse-helper-")
        agent_target = f"{triple.split('-')[0]}-unknown-linux-musl"
        _verify_helper_signature(
            agent_target,
            binary.read_bytes(),
            binary,
            (sig.read_bytes(), cert.read_bytes()),
            trust_roots,
        )
        found.append(binary.name)
    return found


def _trust_roots() -> list[bytes]:
    """The roots of a source checkout (``helper/trust/roots.pub``), or none.

    Only a checkout is looked in (the directory above the package holds
    ``pyproject.toml``): from an installed package that directory is
    ``site-packages``, which this must never read. Until the key ceremony
    (#297) a checkout has no roots file either. A file that is there and
    malformed fails the build rather than being read as "no roots"."""
    from spark_pulse.agent import helper_trust

    checkout = Path(__file__).resolve().parents[2]
    if not (checkout / "pyproject.toml").is_file():
        return []
    path = checkout / "helper" / "trust" / "roots.pub"
    try:
        text = path.read_text()
    except OSError:
        return []
    try:
        return helper_trust.parse_roots(text)
    except ValueError as exc:
        raise HelperSignatureError(f"{path} is malformed: {exc}") from None


def _verify_helper_signature(
    target: str,
    payload: bytes,
    source: Path,
    signatures: tuple[bytes, bytes],
    roots: list[bytes],
) -> None:
    """The checks ``helper-trust.py verify`` makes, over the payload that is
    about to ship. With no roots to check against nothing is verified here (the
    helper still refuses what it cannot verify on the node)."""
    from spark_pulse.agent import helper_trust

    # A signed helper must say which version it is, roots or no roots: the
    # signature covers it, and the node cannot verify without it.
    version = helper_version_of(source)
    if not version:
        raise HelperSignatureError(
            f"{source.name} has a signature but no recorded version "
            f"({source.name}.version) to verify it for"
        )
    if not roots:
        return
    try:
        helper_trust.verify_bundle(
            roots,
            0,
            helper_target_for_agent_target(target),
            HELPER_PROTOCOL_VERSION,
            hashlib.sha256(payload).digest(),
            version,
            signatures[0],
            signatures[1],
        )
    except helper_trust.Refusal as refusal:
        raise HelperSignatureError(
            f"the signature beside {source.name} does not verify: {refusal}"
        ) from None
    except helper_trust.MlDsaUnavailable as unavailable:
        raise HelperSignatureError(str(unavailable)) from None


class MissingAgentBinary(RuntimeError):
    """No agent binary for the target, and therefore nothing to install.

    Raised rather than falling back to anything. There is no second way to put
    an agent on a node any more, and an installer that appeared to work while
    shipping something unrunnable is worse than one that refuses.
    """


def packaged_digests() -> dict[str, str]:
    """SHA-256 of every agent binary this control plane ships, by target.

    What a node's reported ``binary_sha256`` is compared against to say it
    runs what we would install. Read once per process: the binaries are
    package data and do not change under a running control plane.
    """
    global _DIGESTS
    if _DIGESTS is None:
        found: dict[str, str] = {}
        directory = binary_dir()
        if directory.is_dir():
            for path in sorted(directory.glob("spark-pulse-agent-*")):
                if path.is_file():
                    found[path.name.removeprefix("spark-pulse-agent-")] = (
                        hashlib.sha256(path.read_bytes()).hexdigest()
                    )
        # The control node's own agent runs the host binary, which on a
        # developer's machine is a cargo build rather than package data. It is
        # what this control plane runs, so it counts as what it ships.
        try:
            host = host_binary()
        except MissingAgentBinary:
            host = None
        if host is not None and host.is_file():
            found.setdefault("host", hashlib.sha256(host.read_bytes()).hexdigest())
        _DIGESTS = found
    return dict(_DIGESTS)


_DIGESTS: dict[str, str] | None = None


def is_current(digest: str, platform: str = "") -> bool:
    """Whether a node reporting ``digest`` runs what this control plane ships.

    With the node's platform known, only the binary for *its* architecture
    counts (plus the host binary, which is what the control node runs): an
    x86_64 node reporting the aarch64 digest is not current, it is impossible,
    and a node whose digest matches some other architecture's binary must not
    read as up to date. With the platform unknown — an agent too old to say —
    any shipped digest counts, as before.
    """
    if not digest:
        return False
    digests = packaged_digests()
    target = target_for_platform(platform)
    if target and target in digests:
        return digest in (digests[target], digests.get("host"))
    return digest in digests.values()


def helper_binary(target: str) -> Path | None:
    """The built helper for the *agent* ``target``'s architecture, or ``None``.

    Not an error when absent: a release with no helper still builds, and the
    bundle then carries the agent alone (signing and a release guard are #300).
    """
    helper_target = helper_target_for_agent_target(target)
    if not helper_target:
        return None
    path = binary_dir() / f"spark-pulse-helper-{helper_target}"
    return path if path.is_file() else None


def helper_signatures(target: str) -> tuple[bytes, bytes] | None:
    """The ``.sig`` and ``.cert`` built beside the helper for the agent
    ``target``'s architecture (#300 writes them), or ``None`` when either is
    missing: an unsigned helper is never staged or pushed (#302)."""
    path = helper_binary(target)
    if path is None:
        return None
    sig, cert = Path(f"{path}.sig"), Path(f"{path}.cert")
    if not (sig.is_file() and cert.is_file()):
        return None
    return sig.read_bytes(), cert.read_bytes()


def helper_version_of(binary: Path | str) -> str:
    """The version recorded beside a helper build, whole (``2.6.0.dev3``,
    ``2.6.0-rc.1``), or ``""``.

    ``build-helper.sh`` writes ``spark-pulse-helper-<triple>.version`` (the
    baked ``SPARK_PULSE_VERSION``) next to the binary. Read as a file: a helper
    is never executed to learn its version, and a Linux build cannot be run on
    a developer's Mac anyway.
    """
    path = Path(f"{binary}.version")
    try:
        text = path.read_text()
    except OSError:
        return ""
    fields = text.split()
    token = fields[-1] if fields else ""
    return token if re.match(r"\d", token) else ""


def helper_digests() -> dict[str, str]:
    """SHA-256 of every helper binary this control plane ships, by target.

    The helper's counterpart to :func:`packaged_digests`. Agent currency never
    reads it: ``/api/nodes`` still decides that from the agent digest alone.
    """
    global _HELPER_DIGESTS
    if _HELPER_DIGESTS is None:
        found: dict[str, str] = {}
        directory = binary_dir()
        if directory.is_dir():
            for path in sorted(directory.glob("spark-pulse-helper-*")):
                if path.is_file() and path.suffix not in HELPER_SIDECARS:
                    found[path.name.removeprefix("spark-pulse-helper-")] = (
                        hashlib.sha256(path.read_bytes()).hexdigest()
                    )
        _HELPER_DIGESTS = found
    return dict(_HELPER_DIGESTS)


_HELPER_DIGESTS: dict[str, str] | None = None


def is_helper_current(digest: str, platform: str = "") -> bool:
    """Whether a node's staged helper digest is what this control plane ships.

    With the platform known only that architecture's helper counts, and a
    platform that maps to no helper target is never current; unknown (empty),
    any shipped helper does. An empty digest is never current. Consumed by the
    helper install and currency work (#250, #302); not wired to a route yet.
    """
    if not digest:
        return False
    digests = helper_digests()
    if platform:
        agent_target = target_for_platform(platform)
        helper_target = (
            helper_target_for_agent_target(agent_target) if agent_target else ""
        )
        if not helper_target:
            return False
        return digests.get(helper_target) == digest
    return digest in digests.values()


def agent_binary(target: str = DEFAULT_TARGET) -> Path:
    """The built agent for ``target``, or a refusal naming how to build it."""
    known = known_target(target)
    if known:
        path = binary_dir() / f"spark-pulse-agent-{known}"
        if path.is_file():
            return path
    raise MissingAgentBinary(
        f"no agent binary for {target} at "
        f"{binary_dir() / ('spark-pulse-agent-' + target)}. Build one with "
        f"`TARGET={target} ./scripts/build-agent.sh`, or install a spark-pulse "
        "release, which ships one."
    )


def host_target() -> str:
    """The triple for the machine this process is running on.

    Only two matter: a Spark, and a developer's laptop. On a Spark this is the
    same triple the bundle ships, which is why the control node can run the
    very binary it hands to its peers.
    """
    import platform

    machine = platform.machine().lower()
    arch = "aarch64" if machine in ("aarch64", "arm64") else machine
    if platform.system() == "Darwin":
        return f"{arch}-apple-darwin"
    return f"{arch}-unknown-linux-musl"


def host_binary() -> Path:
    """An agent this machine can execute, for the control node's own agent.

    Looked for by *this host's* triple only — never falling back to the triple
    the bundle ships. On a Spark those are the same string, so the fallback
    would buy nothing; anywhere else it would hand this machine a binary built
    for a different operating system and the failure would be an exec error
    with no clue in it. A cargo build is accepted last, purely so a developer
    who has just built the crate does not also have to package it.
    """
    candidates = [binary_dir() / f"spark-pulse-agent-{host_target()}"]
    crate = Path(__file__).resolve().parents[2] / "agent" / "target"
    candidates += [
        crate / "release" / "spark-pulse-agent",
        crate / "debug" / "spark-pulse-agent",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise MissingAgentBinary(
        f"no agent binary this machine can run ({host_target()}). Build one "
        "with `./scripts/build-agent.sh`, or `cd agent && cargo build` for a "
        "native one."
    )


#: Run on the node the moment the bundle is unpacked. ``--help`` loads the
#: whole program and exits 0, so a binary for the wrong architecture fails
#: here, named, with nothing installed and nothing started.
VERIFY_COMMAND = "--help"


@dataclass(frozen=True)
class AgentBundle:
    """The bytes to ship, and what they are."""

    version: str
    digest: str
    data: bytes
    target: str
    binary_size: int = 0
    #: Why the helper was left out of this bundle (its signature did not
    #: verify), or empty. The agent still ships; callers say why the helper
    #: did not.
    helper_error: str = ""

    @property
    def name(self) -> str:
        """The directory this unpacks into. Version *and* content, so two
        builds of one version never share a directory."""
        return f"{self.version}-{self.digest[:12]}"

    @property
    def size(self) -> int:
        return len(self.data)


def build_bundle(
    *,
    target: str = DEFAULT_TARGET,
    binary: Path | None = None,
    cache_dir: Path | None = None,
    helper: Path | None = None,
    roots: list[bytes] | None = None,
    strict: bool = False,
) -> AgentBundle:
    """Build (or reuse) the bundle for this control plane's version.

    ``cache_dir`` makes a second install of the same version free: the bundle
    is content-addressed, so a cached file is either exactly the bytes that
    would be built or it is not used.

    ``helper`` is the glibc helper to pack as ``bin/spark-pulse-helper``;
    omitted, the packaged one for the target's architecture is used when there
    is one *and* ``binary`` is also omitted; otherwise the bundle is the agent
    alone. A helper whose signature does not verify is **left out** and the
    reason is on ``helper_error``, so no caller can forget the fallback and an
    agent update is never blocked by it; ``strict=True`` raises
    :class:`HelperSignatureError` instead (the release guard).
    """
    source = binary or agent_binary(target)
    payload = source.read_bytes()
    # Auto-pick only for a packaged agent: a caller handing in its own agent
    # binary (a test, a host build) is not asking for the packaged helper.
    helper_source = helper or (helper_binary(target) if binary is None else None)
    helper_payload = helper_source.read_bytes() if helper_source else None
    signatures = (
        helper_signatures(target) if helper is None and helper_payload else None
    )
    helper_error = ""
    if signatures is not None and helper_source is not None:
        try:
            _verify_helper_signature(
                target,
                helper_payload,
                helper_source,
                signatures,
                _trust_roots() if roots is None else roots,
            )
        except HelperSignatureError as exc:
            if strict:
                raise
            helper_error = str(exc)
            helper_payload = signatures = None

    buffer = io.BytesIO()
    # Every member's mtime is zero *and* so is the gzip header's, which is the
    # part that is easy to miss: `tarfile.open(mode="w:gz")` stamps the current
    # time into the gzip header, so two builds of identical inputs produced
    # different bytes, a different digest and therefore a different install
    # directory — and the bundle cache never hit. Wrapping an explicit
    # GzipFile with `mtime=0` is what makes the bundle content-addressed in
    # fact rather than only in intent.
    with gzip.GzipFile(fileobj=buffer, mode="wb", compresslevel=6, mtime=0) as raw:
        with tarfile.open(fileobj=raw, mode="w") as tar:
            _add_bytes(tar, "bin/spark-pulse-agent", payload, 0o755)
            recorded: dict[str, object] = {
                "version": __version__,
                "target": target,
                "binary_sha256": hashlib.sha256(payload).hexdigest(),
                "binary_size": len(payload),
            }
            if helper_payload is not None:
                _add_bytes(tar, "bin/spark-pulse-helper", helper_payload, 0o755)
                recorded["helper_sha256"] = hashlib.sha256(helper_payload).hexdigest()
                recorded["helper_size"] = len(helper_payload)
                recorded["helper_protocol"] = HELPER_PROTOCOL_VERSION
                recorded["helper_target"] = helper_target_for_agent_target(target)
                if signatures is not None:
                    _add_bytes(tar, "bin/spark-pulse-helper.sig", signatures[0], 0o644)
                    _add_bytes(tar, "bin/spark-pulse-helper.cert", signatures[1], 0o644)
                    recorded["helper_signed"] = True
                shipped = helper_version_of(helper_source)
                if shipped:
                    recorded["helper_version"] = shipped
            # The helper's templates, which the agent's installer fills in
            # until it renders them itself (#361). The unit and the sudoers
            # drop-ins are rendered by the agent (#359), not shipped.
            # Imported here because bootstrap imports this module.
            from spark_pulse.agent.bootstrap import render_helper_templates

            if helper_payload is not None:
                for fname, text in render_helper_templates().items():
                    _add_bytes(tar, f"helper/{fname}.in", text.encode(), 0o644)
            _add_bytes(
                tar,
                "BUNDLE.json",
                json.dumps(recorded, indent=2, sort_keys=True).encode(),
                0o644,
            )
    data = buffer.getvalue()
    bundle = AgentBundle(
        version=__version__,
        digest=hashlib.sha256(data).hexdigest(),
        data=data,
        target=target,
        binary_size=len(payload),
        helper_error=helper_error,
    )
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / f"spark-pulse-agent-{bundle.name}.tar.gz").write_bytes(data)
    return bundle


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes, mode: int) -> None:
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mode = mode
    info.mtime = 0
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    tar.addfile(info, io.BytesIO(data))


def bundle_binary(bundle: AgentBundle) -> bytes:
    """The agent binary inside ``bundle``: the one file an SSH install uploads
    and runs (``spark-pulse-agent install``), since the installer lays the
    release out itself."""
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        try:
            member = tar.extractfile("bin/spark-pulse-agent")
        except KeyError:
            member = None
        if member is None:
            raise MissingAgentBinary("the bundle carries no bin/spark-pulse-agent")
        return member.read()


def unpack_for_test(bundle: AgentBundle, destination: Path) -> Path:
    """Unpack a bundle locally. Used by the simulated node, and by tests."""
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(bundle.data), mode="r:gz") as tar:
        _extract_all(tar, destination)
    return destination


def _extract_all(tar: tarfile.TarFile, destination: Path) -> None:
    root = destination.resolve()
    for member in tar.getmembers():
        target = (destination / member.name).resolve()
        # ``is_relative_to``, not ``startswith``: a string prefix test accepts
        # ``/tmp/dest-evil`` for a destination of ``/tmp/dest``, because the
        # separator is not part of the comparison.
        if target != root and not target.is_relative_to(root):
            raise RuntimeError(f"refusing path traversal in bundle: {member.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        extracted = tar.extractfile(member)
        if extracted is None:
            continue
        target.write_bytes(extracted.read())
        target.chmod(member.mode)


def cached_bundle(cache_dir: Path, name: str) -> bytes | None:
    """Bytes of a previously built bundle, if the cache still holds them."""
    path = cache_dir / f"spark-pulse-agent-{name}.tar.gz"
    if path.exists():
        return path.read_bytes()
    return None


def prune_cache(cache_dir: Path, keep: int = 3) -> int:
    """Keep the newest ``keep`` bundles; return how many were removed."""
    if not cache_dir.is_dir():
        return 0
    files = sorted(
        cache_dir.glob("spark-pulse-agent-*.tar.gz"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = 0
    for path in files[keep:]:
        path.unlink(missing_ok=True)
        removed += 1
    return removed
