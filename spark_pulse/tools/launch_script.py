"""Launch script analysis, patching, and distribution for cluster deployments.

Replaces the --launch-script functionality from launch-cluster.sh.
Provides script analysis, parallelism extraction, patching, and distribution
to cluster nodes via SSH and node-bound container services.
"""

from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spark_pulse.tools.parallelism import parse_parallelism


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Validation results for a launch script or mod."""

    healthy: bool
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @classmethod
    def ok(cls, warnings: list[str] | None = None) -> ValidationResult:
        """Create a successful validation result."""
        return cls(
            healthy=True,
            warnings=warnings or [],
            errors=[],
        )

    @classmethod
    def fail(
        cls, errors: list[str], warnings: list[str] | None = None
    ) -> ValidationResult:
        """Create a failed validation result."""
        return cls(
            healthy=False,
            warnings=warnings or [],
            errors=errors,
        )


@dataclass(frozen=True, slots=True)
class LaunchScriptInfo:
    """Analysis result for a launch script."""

    path: Path
    command_line: str | None = None
    parallelism: dict[str, int] = field(
        default_factory=lambda: {"tp": 1, "pp": 1, "dp": 1}
    )
    backend: str | None = None
    has_model_flag: bool = False
    is_valid: bool = False
    validation: ValidationResult | None = None


@dataclass(frozen=True, slots=True)
class PatchedScriptBundle:
    """Bundle of per-node patched scripts managed by TemporaryDirectory.

    The caller owns the TemporaryDirectory lifecycle and must call cleanup()
    when done, or the context manager will handle it.
    """

    temp_dir: tempfile.TemporaryDirectory[str]
    scripts: dict[int, Path] = field(default_factory=dict)
    original_script: Path = field(default_factory=Path)
    total_nodes: int = 0
    master_addr: str = "127.0.0.1"
    master_port: int = 29500

    def __enter__(self) -> PatchedScriptBundle:
        return self

    def __exit__(self, *args: Any) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        """Clean up temporary patched scripts."""
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass

    def script_path(self, node_rank: int) -> Path | None:
        """Get the patched script path for a given node rank."""
        return self.scripts.get(node_rank)


# Dangerous patterns that should never appear in mod run.sh
DANGEROUS_PATTERNS: list[str] = [
    r"rm\s+-rf\s+/",
    r"mkfs",
    r"dd\s+if=shutdown",
    r"\breboot\b",
    r"shutdown\s+-h",
    r"dd\s+if=/dev/",
]

MAX_MOD_SIZE: int = 50 * 1024 * 1024  # 50MB


def validate_launch_script(script_path: Path) -> ValidationResult:
    """Validate a launch script before execution.

    Required checks:
    - Must contain python or vllm in command
    - Warn if --model is missing
    - Detect --tensor-parallel-size, --pipeline-parallel-size, --data-parallel-size
    - Detect ray/mp distributed backend

    Returns ValidationResult with errors/warnings.
    """
    warnings: list[str] = []
    errors: list[str] = []

    if not script_path.exists():
        return ValidationResult.fail(errors=[f"Launch script not found: {script_path}"])

    if not script_path.is_file():
        return ValidationResult.fail(
            errors=[f"Launch script is not a file: {script_path}"]
        )

    try:
        content = script_path.read_text(errors="replace")
    except OSError as e:
        return ValidationResult.fail(errors=[f"Cannot read launch script: {e}"])

    # Check for python/vllm command
    has_python = bool(re.search(r"\bpython\b", content))
    has_vllm = bool(re.search(r"\bvllm\b", content))
    has_exec = bool(re.search(r"^\s*exec\s", content, re.MULTILINE))

    if not (has_python or has_vllm or has_exec):
        errors.append("Launch script does not appear to contain a python/vllm command")

    # Check for --model flag
    has_model = bool(re.search(r"--model\s", content)) or bool(
        re.search(r"--model=", content)
    )
    if not has_model:
        warnings.append("Launch script does not contain --model flag")

    return (
        ValidationResult.ok(warnings=warnings)
        if not errors
        else ValidationResult.fail(errors)
    )


def analyze_launch_script(script_path: Path) -> LaunchScriptInfo:
    """Analyze a launch script before patching.

    1. Read script content
    2. Extract command line (python/vllm invocation)
    3. Parse parallelism flags via parse_parallelism()
    4. Detect distributed backend (ray, mp, etc.)
    5. Check for --model flag
    6. Validate script

    Returns LaunchScriptInfo with analysis results.
    """
    validation = validate_launch_script(script_path)

    try:
        content = script_path.read_text(errors="replace")
    except OSError:
        content = ""

    # Extract command line - look for python or vllm invocation
    command_line: str | None = None
    for line in content.splitlines():
        stripped = line.strip()
        if re.match(r"\bpython\b", stripped) or re.match(r"\bvllm\b", stripped):
            # Skip comment lines
            if not stripped.startswith("#"):
                command_line = stripped
                break

    # Parse parallelism from the script content
    try:
        parallelism = parse_parallelism(content)
    except Exception:
        parallelism = {"tp": 1, "pp": 1, "dp": 1}

    # Detect distributed backend
    backend: str | None = None
    if re.search(r"--distributed-executor-backend\s+ray\b", content) or re.search(
        r"--distributed-executor-backend=ray\b", content
    ):
        backend = "ray"
    elif re.search(r"--distributed-executor-backend\s+mp\b", content) or re.search(
        r"--distributed-executor-backend=mp\b", content
    ):
        backend = "mp"

    # Check for --model flag
    has_model = bool(re.search(r"--model\s", content)) or bool(
        re.search(r"--model=", content)
    )

    return LaunchScriptInfo(
        path=script_path,
        command_line=command_line,
        parallelism=parallelism,
        backend=backend,
        has_model_flag=has_model,
        is_valid=validation.healthy,
        validation=validation,
    )


class LaunchScriptManager:
    """Manages launch script lifecycle: resolve -> analyze -> patch -> distribute.

    Depends on:
    - parse_parallelism() from Phase 3 for parallelism extraction
    - validate_launch_script() for pre-flight validation
    """

    def resolve(self, path: str) -> Path:
        """Resolve a launch script path.

        Absolute only: resolving a relative name against the process's
        working directory would read whatever the server happened to be
        started from.
        """
        p = Path(path)
        if not p.is_absolute():
            raise FileNotFoundError(f"Launch script path must be absolute: {path}")
        if not p.exists():
            raise FileNotFoundError(f"Launch script not found: {p}")
        return p

    def analyze(self, script_path: Path) -> LaunchScriptInfo:
        """Analyze script before patching."""
        return analyze_launch_script(script_path)

    def create_patched_bundle(
        self,
        script_path: Path,
        total_nodes: int,
        master_addr: str = "127.0.0.1",
        master_port: int = 29500,
    ) -> PatchedScriptBundle:
        """Create per-node patched copies in a TemporaryDirectory.

        Patching strategy (improved from launch-cluster.sh sed):
        1. Read script content
        2. Strip --distributed-executor-backend flag and its value
        3. Filter empty/backslash-only lines
        4. Strip trailing backslash from last line
        5. Append --nnodes, --node-rank, --master-addr, --master-port, --headless

        Returns PatchedScriptBundle with TemporaryDirectory (caller must cleanup).
        """
        validation = validate_launch_script(script_path)
        if not validation.healthy:
            raise ValueError(
                f"Launch script validation failed: {'; '.join(validation.errors)}"
            )

        content = script_path.read_text(errors="replace")

        # Strip --distributed-executor-backend and its value
        content = re.sub(r"--distributed-executor-backend\s+\S+", "", content)
        content = re.sub(r"--distributed-executor-backend=\S+", "", content)

        # Create temp directory for patched scripts
        temp_dir = tempfile.TemporaryDirectory(prefix="spark-pulse-scripts-")
        scripts: dict[int, Path] = {}

        for node_rank in range(total_nodes):
            patched = content

            # Filter empty/backslash-only lines (collapse continuations)
            lines = patched.splitlines()
            filtered_lines: list[str] = []
            for line in lines:
                stripped = line.strip()
                if stripped == "" or stripped == "\\":
                    continue
                filtered_lines.append(line)
            patched = "\n".join(filtered_lines)

            # Strip trailing backslash from last line
            if patched.endswith("\\"):
                patched = patched.rstrip("\\").rstrip()

            # Append distributed args
            distributed_args = (
                f"--nnodes {total_nodes} "
                f"--node-rank {node_rank} "
                f"--master-addr {master_addr} "
                f"--master-port {master_port} "
                "--headless"
            )
            patched = f"{patched}\n{distributed_args}"

            script_file = Path(temp_dir.name) / f"node{node_rank}.sh"
            script_file.write_text(patched, errors="replace")
            scripts[node_rank] = script_file

        return PatchedScriptBundle(
            temp_dir=temp_dir,
            scripts=scripts,
            original_script=script_path,
            total_nodes=total_nodes,
            master_addr=master_addr,
            master_port=master_port,
        )

    def cleanup(self, bundle: PatchedScriptBundle) -> None:
        """Clean up temporary patched scripts."""
        bundle.cleanup()


class LaunchScriptDistributor:
    """Copies a patched script into a node's container.

    One code path, because there is one transport: the node-bound container
    service copies the script in, and the service knows which node it belongs
    to. What this replaces had two — ``docker cp`` on the head and
    ``scp``-then-``docker cp`` on a worker — and the head branch copied from
    ``/tmp/exec-script.sh`` *inside the container*, a path nothing had put
    anything at. It could only ever have worked by accident.

    The head-and-workers walk that sat on top of this went with the cluster
    orchestrator that produced such a shape; a deployment is a gang of ranks
    and the native runtime copies each rank's script itself.
    """

    def __init__(self, services: Any = None):
        from spark_pulse.tools.node_service import NodeServices

        self._services = services or NodeServices()

    def _service(self, address: str) -> Any:
        """The container service for the node at ``address``."""
        from spark_pulse.tools.node_service import node_for

        return self._services(node_for(address))

    def deploy_to_node(
        self,
        node: Any,
        script: Path,
        container_name: str,
    ) -> None:
        """Copy a patched script into a node's container.

        Args:
            node: ClusterNode with ip, role, container_name attributes
            script: Path to the patched script
            container_name: Name of the target container
        """
        self._service(node.ip).copy_to_container(
            container_name, str(script), "/workspace/exec-script.sh"
        )


#: The most one file of a mod is read for the content check.
_MAX_SCANNED_FILE = 2 * 1024 * 1024


def _mod_text_files(mod_path: Path) -> tuple[list[Path], list[str]]:
    """Every regular text file in a mod directory, ``run.sh`` first, and the
    names of those that were not read (binary, or too large to be a script).
    Links are not followed; they are refused separately."""
    if not mod_path.is_dir():
        return [], []
    found: list[Path] = []
    skipped: list[str] = []
    for path in sorted(mod_path.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        name = str(path.relative_to(mod_path))
        try:
            if path.stat().st_size > _MAX_SCANNED_FILE:
                skipped.append(f"{name} (too large to scan)")
                continue
            with open(path, "rb") as handle:
                if b"\0" in handle.read(4096):
                    skipped.append(f"{name} (binary)")
                    continue
        except OSError:
            skipped.append(f"{name} (unreadable)")
            continue
        found.append(path)
    found.sort(key=lambda p: (p != mod_path / "run.sh", str(p)))
    return found, skipped


def _resolved(path: Path) -> Path | None:
    """``path`` with every link followed, or ``None`` when that cannot be done
    (a loop, a dangling link, a name the filesystem refuses)."""
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None


def resolve_mod_dir(mod: str) -> Path:
    """Locate a recipe's mod on disk: one plain directory name under the
    operator's ``custom-mods`` (``mods/x``, ``x`` or ``custom-x``), with a
    ``run.sh``. ``FileNotFoundError`` names where it looked."""
    from spark_pulse.tools import custom_files

    name = mod.removeprefix("mods/")
    custom_root = custom_files.custom_mods_dir()
    prefix = custom_files.CUSTOM_PREFIX
    names = [name]
    if name.startswith(prefix):
        names.append(name.removeprefix(prefix))
    candidates: list[Path] = []
    for plain in names:
        # One plain directory name, so ``../x``, ``a/b`` and an absolute path
        # name nothing.
        if not plain or plain in {".", ".."} or "/" in plain or "\\" in plain:
            continue
        candidates.append(custom_root / plain)
    root = _resolved(custom_root)
    problems: list[str] = []
    for candidate in candidates:
        if not candidate.exists() and not candidate.is_symlink():
            continue
        # Resolved, so a symlink that leaves custom-mods is refused too.
        target = _resolved(candidate)
        if root is None or target is None:
            problems.append(
                f"{candidate} cannot be resolved (a link loop or a dangling link)"
            )
            continue
        if not target.is_relative_to(root):
            problems.append(f"{candidate} leads out of custom-mods")
            continue
        if (candidate / "run.sh").is_file():
            return candidate
    detail = "; ".join(problems) or "looked in " + ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(f"mod '{mod}' has no run.sh; {detail}")


def check_mods(mods: list[str], network_policy: str = "warn") -> ValidationResult:
    """Resolve and check every mod a deploy names, once, before anything is
    pulled or started. Errors refuse the deploy; warnings are shown in the
    preview."""
    errors: list[str] = []
    warnings: list[str] = []
    for mod in mods:
        try:
            path = resolve_mod_dir(mod)
        except FileNotFoundError as exc:
            errors.append(str(exc))
            continue
        result = validate_mod_content(path, network_policy=network_policy)
        warnings.extend(f"mod '{mod}': {w}" for w in result.warnings)
        errors.extend(f"mod '{mod}' refused: {e}" for e in result.errors)
    return ValidationResult(healthy=not errors, warnings=warnings, errors=errors)


def validate_mod_content(
    mod_path: Path,
    network_policy: str = "warn",
) -> ValidationResult:
    """Security validation for mod content.

    Scans run.sh and any .py files for dangerous patterns.

    Required:
    - run.sh exists (directory or zip)

    Reject:
    - rm -rf /, mkfs, dd if=shutdown, reboot
    - Size exceeds MAX_MOD_SIZE (default 50MB)
    - Zip bomb detection (>10x compression ratio)
    - Network access commands when policy is "deny"

    Warn:
    - sudo usage
    - curl/wget (network access, when policy is "warn")

    Args:
        mod_path: Path to the mod directory or zip file.
        network_policy: Network access policy - "allow", "warn", or "deny".

    Returns ValidationResult.
    """
    warnings: list[str] = []
    errors: list[str] = []

    if not mod_path.exists():
        return ValidationResult.fail(errors=[f"Mod path does not exist: {mod_path}"])

    # Size check
    try:
        mod_size = mod_path.stat().st_size
        if mod_size > MAX_MOD_SIZE:
            errors.append(
                f"Mod exceeds maximum size {MAX_MOD_SIZE} bytes (got {mod_size})"
            )
    except OSError as e:
        errors.append(f"Cannot stat mod path: {e}")
        return ValidationResult.fail(errors=errors)

    # Symlinks that lead out of the mod are refused: every entry is copied
    # into the container, and a link would carry a file from elsewhere in.
    if mod_path.is_dir():
        root = _resolved(mod_path) or mod_path
        for entry in sorted(mod_path.rglob("*")):
            if not entry.is_symlink():
                continue
            target = _resolved(entry)
            if target is None:
                errors.append(
                    f"{entry.relative_to(mod_path)} is a symlink that cannot be "
                    "resolved (a loop or a dangling link)"
                )
            elif not target.is_relative_to(root):
                errors.append(
                    f"{entry.relative_to(mod_path)} is a symlink that leads out of the mod"
                )

    # Scan every text file the mod carries (run.sh first), not run.sh alone:
    # whatever is in the directory is copied and run.sh may call any of it.
    network_patterns = [
        r"\bcurl\b",
        r"\bwget\b",
        r"\bpip\s+install\b",
        r"\bapt\b",
        r"\byum\b",
        r"\bdnf\b",
    ]
    has_network = False
    scanned, skipped = _mod_text_files(mod_path)
    if skipped:
        warnings.append("not scanned: " + ", ".join(skipped))
    for path in scanned:
        name = path.name if path.parent == mod_path else str(path.relative_to(mod_path))
        try:
            content = path.read_text(errors="replace")
        except OSError as e:
            errors.append(f"Cannot read {name}: {e}")
            continue
        for pattern in DANGEROUS_PATTERNS:
            if re.search(pattern, content):
                errors.append(f"Dangerous pattern detected in {name}: {pattern}")
        if "sudo" in content:
            warnings.append(f"{name} uses sudo")
        has_network = has_network or any(
            re.search(p, content) for p in network_patterns
        )
    if has_network:
        if network_policy == "deny":
            errors.append(
                "Mod contains network access commands (curl/wget/pip). "
                "Network access is denied by policy."
            )
        elif network_policy == "warn":
            warnings.append(
                "Mod contains network access commands (curl/wget/pip). "
                "Ensure this is expected behavior."
            )
        # "allow": no action

    # Zip bomb detection
    if mod_path.suffix == ".zip":
        try:
            import zipfile

            with zipfile.ZipFile(mod_path) as zf:
                total_uncompressed = sum(info.file_size for info in zf.infolist())
                total_compressed = sum(info.compress_size for info in zf.infolist())
                if total_compressed > 0:
                    ratio = total_uncompressed / total_compressed
                    if ratio > 10:
                        errors.append(
                            f"Possible zip bomb: compression ratio {ratio:.1f}x"
                        )
        except zipfile.BadZipFile:
            errors.append("Invalid zip file")

    healthy = len(errors) == 0
    return ValidationResult(
        healthy=healthy,
        warnings=warnings,
        errors=errors,
    )
