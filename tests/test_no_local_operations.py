"""One path to a node, including the node this process runs on.

The control plane coordinates; the agent on each node executes. That is the
whole design of `docs/design/cluster-agent-plan.md`, and `node_service.service_for`
holds up its half — it has no local branch, because this process runs an agent
for itself and reaches it over loopback exactly as it reaches a peer.

What that guarantee is worth depends on callers actually using it. Two did not.
`native_runtime.rank_services` sent the empty address — the record's sentinel
for "this machine" — straight to `tools.docker`, so rank zero of a solo
deployment drove Docker from Python while rank one of a two-node deployment
drove it through an agent: two implementations of one operation, and the
untested one was the one nearly every install runs. `tools.images` did the same
for every pull, list, inspect and delete.

These tests are the ratchet. They read the source, because the property is
about which module a call goes to rather than what it returns, and a runtime
assertion would only fire on the paths a test already covers.

Reading a machine's own hardware used to be the exception here: `tools.system`
shelled out to `nvidia-smi` and `/proc` for the monitoring panels, and the
page was single-node as a result. That is gone — `GetNodeStats` is a command
now, so every node answers for itself and the control node is not a special
case. The pre-flight's host probes followed: `tools.preflight` sends each one
as a typed `CheckNode` request to the node's own agent, the control node over
loopback, so it no longer shells out, sends shell or logs in. So did the caches: `tools.cache`
walked and emptied `~/.cache` in this process, which made the Library's Caches
section answer for the control node and call it the cluster, and it is now
`ScanCache`/`CleanCache` on every node's own agent. What remains outside is
`tools.discovery`, which enumerates this host's interfaces before there is any
node to ask.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "spark_pulse" / "tools"

#: Modules allowed to reach the container service without a node.
#:
#: ``docker`` *is* that service. ``node_service`` binds it to a node but only
#: imports it (nothing there builds or reaches one without a node), so it needs
#: no excuse. Everything else goes through the seam.
MAY_TOUCH_DOCKER_DIRECTLY = {"docker.py"}


def _excuse(module: str, reason: str, *functions: str) -> dict[str, str]:
    """``module::function`` entries sharing one reason.

    An excuse names the function that does the thing, not the file, so a second
    ``subprocess.run`` added to an excused module somewhere else in it is a
    finding rather than a free pass. ``"<module>"`` is code at import time.
    """
    return {f"{module}::{function}": reason for function in functions}


#: Functions that legitimately write to *this* machine's filesystem, and why.
#:
#: The distinction is whose state it is. The control plane's own config,
#: caches and recipe directories are this process's to write; a node's Docker
#: images, its model cache and its containers are not, and reach it through
#: the agent. A module that deletes something on a node without naming the
#: node is deleting it here and reporting it as everywhere — which is how a
#: 26 GB model came to be removed from one Spark out of four while the page
#: said it was gone.
MAY_TOUCH_THE_FILESYSTEM: dict[str, str] = {
    **_excuse(
        "self_update.py",
        "the control plane's own state: its backup directory, its upgrade "
        "record and, on the way back, its own database file (#643)",
        "_backup",
        "_check",
        "_download",
        "_roll_back",
        "_write_state",
    ),
    **_excuse(
        "backends/docker/lora_adapters.py",
        "not this machine: the file is copied into a run's container and run "
        "there by the container's own Python, where it makes a directory "
        "under /loras; the control plane only ever reads it (#691)",
        "build",
    ),
    **_excuse(
        "atomic_json.py",
        "the temp file it renames into place, by definition",
        "write_text_atomic",
    ),
    **_excuse(
        "atomic_json.py",
        "the lock file beside the control plane's own settings and secrets "
        "(~/.config/spark-pulse), so two savers cannot lose each other's keys",
        "file_lock",
    ),
    **_excuse(
        "benchmarking.py",
        "the temp file llama-benchy writes its JSON report to on this machine, "
        "read back and deleted here",
        "_run_llama_benchy",
    ),
    **_excuse(
        "models.py",
        "the model manifests the control plane keeps under ~/.config/spark-pulse "
        "(its own state: what the verifier checks a node's listing against)",
        "_forget_filter",
        "_run_node_download",
        "_store_manifest",
        "_write_manifest",
    ),
    **_excuse(
        "docker.py",
        "the executor itself — it runs *on* the node, as the agent",
        "DockerService.ensure_directories",
    ),
    **_excuse(
        "launch_script.py",
        "a temp directory it owns, copied into containers",
        "LaunchScriptManager.create_patched_bundle",
    ),
    **_excuse(
        "ssh.py",
        "its own directory under ~/.config/spark-pulse: the control sockets, "
        "and the known_hosts holding the keys bootstrap confirmed",
        "_write_known_hosts",
        "ensure_control_dir",
    ),
    **_excuse(
        "custom_files.py",
        "the operator's own recipe and mod directories",
        "_ensure_dirs",
        "_put_in_place",
        "_recover_mods_dir",
        "_unpack",
        "delete_custom_mod",
        "delete_custom_recipe",
        "save_custom_mod",
        "save_custom_recipe",
        "_store_mod",
        "upload_custom_recipe",
    ),
    **_excuse(
        "hub_cache.py",
        "a standalone layout/verification module with no node in it",
        "_prune_empty_dirs",
        "narrow_snapshot",
        "write_marker",
    ),
    **_excuse(
        "oci_registry.py",
        "the control plane's own registry cache and recipe files",
        "_cache_path",
        "_clear_cache",
        "_collection_layout",
        "_extract_recipes_from_layout",
        "_oras_pull_to_layout",
        "_pull_oci_to_layout",
        "_read_cache",
        "_write_cache",
        "_write_collection",
        "_write_collection_recipes",
        "_write_recipe",
        "_write_recipe_meta",
        "clear_oci_cache",
        "uninstall_oci_recipe",
    ),
    **_excuse(
        "backends/docker/lifecycle.py",
        "the temp launch script it hands to copy_to_container",
        "_deploy_script",
    ),
    **_excuse("registry.py", "the local registry container's data directory", "start"),
}

#: Modules allowed to signal a process, and why.
#:
#: Empty, and that is the point. Every process this system ends goes through
#: `TerminateProcess` on the node that holds it, because the same pid on two
#: Sparks is two different processes and only one of them is on this machine.
#: The last exception was the pre-native record teardown, and it went with the
#: records it was for.
MAY_SIGNAL_A_PROCESS: dict[str, str] = {
    **_excuse(
        "self_update.py",
        "SIGTERM to this very process and no other pid: the ordinary "
        "shutdown before the unit starts the upgraded control plane (#643); "
        "and signal 0, which only asks whether the command line's own upgrade "
        "is still running",
        "_leave",
        "_alive",
    ),
}

#: Functions that legitimately shell out, and what for.
#:
#: Each is about *this machine as a machine* rather than as a node: its
#: hardware, its network, its SSH client, its registry daemon. A node-scoped
#: operation belongs on the agent instead.
MAY_USE_SUBPROCESS: dict[str, str] = {
    **_excuse(
        "self_update.py",
        "pip and a check of the new build in this process's own Python, and "
        "systemctl show for its own unit: the control plane's package is "
        "this machine's and no node's, and no agent outlives the service it "
        "would have to replace (#643)",
        "_check",
        "_pip",
        "_restart_policy",
    ),
    **_excuse(
        "benchmarking.py",
        "the llama-benchy load generator: a client of a deployment's own "
        "HTTP endpoint, run from this machine by design, never on a node",
        "_run_tool",
    ),
    **_excuse(
        "discovery.py",
        "this host's own interfaces and RoCE devices",
        "_get_default_route_ip",
        "_parse_ibstat",
        "detect_fabric",
        "ibdev2netdev_up",
    ),
    **_excuse(
        "docker.py", "the Docker client itself", "DockerService.copy_to_container"
    ),
    **_excuse("registry.py", "the local registry container", "subprocess_runner"),
    **_excuse(
        "ssh.py",
        "the SSH transport, used for bootstrap only",
        "OpenSSHClient.copy",
        "OpenSSHClient.copy_dir",
        "OpenSSHClient.exec",
        "OpenSSHClient.reverse_tunnel",
    ),
    **_excuse(
        "models.py",
        "the hub-cache verifier it ships over SSH, now only for an "
        "agent without the peer_pull capability (or models.replicate_via: rsync); "
        "with it a node pulls a snapshot from another through the agents",
        "_hf_cache_verify",
    ),
}

#: Which call shapes each ratchet is about. One definition, so the test that
#: finds the offenders and the one that finds the dead excuses cannot disagree.
_SUBPROCESS_PREFIXES = ("subprocess.", "os.system", "os.popen")
_FILESYSTEM_CALLS = {
    "shutil.rmtree",
    "shutil.move",
    "shutil.copytree",
    "os.remove",
    "os.unlink",
    "os.rmdir",
    "os.makedirs",
    "os.rename",
}
#: `path.unlink()`, `path.write_text(...)`, `path.mkdir(...)` — the method name
#: alone, because the receiver is a Path built anywhere.
_FILESYSTEM_METHODS = {"rmtree", "unlink", "write_bytes", "write_text", "mkdir"}
_SIGNAL_CALLS = {"os.kill", "os.killpg", "signal.raise_signal"}


def _tool_modules() -> list[Path]:
    """Every module under ``tools/``, the backends' included (#163).

    Recursive since the Docker lifecycle moved into ``tools/backends/docker/``:
    a flat glob would have let the code that most needs this ratchet leave it
    by changing directory. Only the switch itself, ``tools/__init__.py``, is
    not a tool.
    """
    return sorted(p for p in TOOLS.rglob("*.py") if p != TOOLS / "__init__.py")


def _key(module: Path) -> str:
    """How an allowlist names a module: its path under ``tools/``."""
    return module.relative_to(TOOLS).as_posix()


def _calls(tree: ast.AST) -> list[ast.Call]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call)]


def _dotted(node: ast.AST) -> str:
    """``tools.docker._get_service`` for an attribute chain, else ""."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _calls_by_function(tree: ast.AST) -> list[tuple[str, ast.Call]]:
    """Every call with the qualified name of the function that contains it.

    A decorator, a default value and an annotation run in the *enclosing*
    scope, so they are charged to it. A function defined inside another is
    charged to its outermost function: the parent's excuse covers it (a
    closure cannot be excused apart from the code that makes and runs it).
    """
    found: list[tuple[str, ast.Call]] = []
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)

    def visit(node: ast.AST, scope: list[str], inside_function: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, functions + (ast.ClassDef,)):
                outer = ".".join(scope) or "<module>"
                # Evaluated where the def statement sits.
                header = list(child.decorator_list)
                if isinstance(child, ast.ClassDef):
                    header += list(child.bases) + list(child.keywords)
                else:
                    header += [d for d in child.args.defaults if d is not None]
                    header += [d for d in child.args.kw_defaults if d is not None]
                    header += [
                        a.annotation
                        for a in child.args.posonlyargs
                        + child.args.args
                        + child.args.kwonlyargs
                        if a.annotation is not None
                    ]
                    if child.returns is not None:
                        header.append(child.returns)
                for part in header:
                    for sub in ast.walk(part):
                        if isinstance(sub, ast.Call):
                            found.append((outer, sub))
                inner = (
                    scope
                    if inside_function and not isinstance(child, ast.ClassDef)
                    else [*scope, child.name]
                )
                for statement in child.body:
                    if isinstance(statement, ast.Call):
                        found.append((".".join(inner) or "<module>", statement))
                    visit_one(
                        statement,
                        inner,
                        inside_function or isinstance(child, functions),
                    )
                continue
            if isinstance(child, ast.Call):
                found.append((".".join(scope) or "<module>", child))
            visit(child, scope, inside_function)

    def visit_one(node: ast.AST, scope: list[str], inside_function: bool) -> None:
        # A statement of a body: handle it as a child of a synthetic parent.
        holder = ast.Module(body=[node], type_ignores=[])
        visit(holder, scope, inside_function)

    visit(tree, [], False)
    return found


def _is_subprocess(call: ast.Call) -> str:
    dotted = _dotted(call.func)
    return dotted if dotted.startswith(_SUBPROCESS_PREFIXES) else ""


def _is_filesystem_write(call: ast.Call) -> str:
    dotted = _dotted(call.func)
    if dotted in _FILESYSTEM_CALLS:
        return dotted
    if isinstance(call.func, ast.Attribute) and call.func.attr in _FILESYSTEM_METHODS:
        return call.func.attr
    return ""


def _is_signal(call: ast.Call) -> str:
    dotted = _dotted(call.func)
    return dotted if dotted in _SIGNAL_CALLS else ""


def _doers(module: Path, detect) -> dict[str, set[str]]:
    """``{function: {what it calls}}`` for the calls ``detect`` recognises."""
    tree = ast.parse(module.read_text(encoding="utf-8"))
    found: dict[str, set[str]] = {}
    for function, call in _calls_by_function(tree):
        what = detect(call)
        if what:
            found.setdefault(function, set()).add(what)
    return found


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_no_tool_reaches_the_container_service_without_a_node(module: Path):
    """A container operation names the node it happens on.

    ``tools.docker._get_service()`` is this process's own Docker client. Using
    it is a local operation by construction: there is no node in the call, so
    there is nothing to send to an agent.
    """
    if _key(module) in MAY_TOUCH_DOCKER_DIRECTLY:
        pytest.skip(f"{_key(module)} is the seam itself")

    tree = ast.parse(module.read_text(encoding="utf-8"))
    offenders = [
        _dotted(call.func)
        for call in _calls(tree)
        if _dotted(call.func).endswith("docker._get_service")
    ]

    assert offenders == [], (
        f"{_key(module)} reaches this process's Docker client directly "
        f"({', '.join(offenders)}). Container work goes through "
        "`node_service`, which routes even this machine through its own "
        "agent — that is what makes a solo deployment and a rank of a "
        "cluster the same code path."
    )


#: The module-level conveniences ``tools.docker`` used to carry: each ran this
#: process's own Docker with no node in the call. They are gone, and this keeps
#: them gone — `images_in_use` listed the control plane's own containers
#: through one while claiming to ask the cluster.
DOCKER_CONVENIENCES = {
    "run_container",
    "stop_container",
    "get_container_status",
    "list_managed_containers",
    "get_container_by_deployment",
    "image_exists",
    "pull_image",
    "image_info",
    "list_images",
    "remove_image",
}


def _docker_convenience_uses(tree: ast.AST) -> list[str]:
    """Calls of the module's own container functions, in either spelling:
    through the package (``tools.docker.<fn>``) or imported by name."""
    uses = []
    for call in _calls(tree):
        parts = _dotted(call.func).split(".")
        if (
            len(parts) >= 3
            and parts[0] in {"tools", "docker_tool"}
            and parts[-2] == "docker"
            and parts[-1] in DOCKER_CONVENIENCES
        ):
            uses.append(".".join(parts))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {
            "spark_pulse.tools.docker",
            "spark_pulse.mock.docker",
        }:
            uses += [
                f"from {node.module} import {a.name}"
                for a in node.names
                if a.name in DOCKER_CONVENIENCES
            ]
    return sorted(uses)


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_no_tool_calls_a_container_function_of_the_docker_module(module: Path):
    """``tools.docker.list_managed_containers()`` names no node."""
    if _key(module) in MAY_TOUCH_DOCKER_DIRECTLY:
        pytest.skip(f"{_key(module)} is the seam itself")

    offenders = _docker_convenience_uses(ast.parse(module.read_text(encoding="utf-8")))

    assert offenders == [], (
        f"{_key(module)} calls a container function with no node in it "
        f"({', '.join(offenders)}). Reach the node's service through "
        "`node_service`, which routes even this machine through its own agent."
    )


def test_the_ratchet_catches_both_forms_it_exists_for():
    old = (
        "from spark_pulse import tools\n"
        "from spark_pulse.tools.docker import image_info\n"
        "tools.docker.list_managed_containers()\n"
        "service.list_managed_containers()\n"
    )
    assert _docker_convenience_uses(ast.parse(old)) == [
        "from spark_pulse.tools.docker import image_info",
        "tools.docker.list_managed_containers",
    ]


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_no_tool_constructs_the_container_service_directly(module: Path):
    """Naming the node is not enough if the service is built without one.

    ``docker._get_service()`` is the obvious way to reach this process's own
    Docker client, and the test above forbids it. Constructing
    ``DockerService()`` directly is the same local operation wearing a
    different name: it binds to whatever daemon this machine has and never
    reaches an agent, so a call meant for a peer runs here instead. That is how
    ``reconciliation.py`` came to reap only this node's orphans while the
    ratchet stayed green — it built the client rather than calling the spelling
    the ratchet knew. Container work is built by the seam (`docker`,
    `node_service`) and reached through `node_service`, which routes even this
    machine through its own agent.
    """
    if _key(module) in MAY_TOUCH_DOCKER_DIRECTLY:
        pytest.skip(f"{_key(module)} is the seam itself")

    tree = ast.parse(module.read_text(encoding="utf-8"))
    offenders = sorted(
        _dotted(call.func)
        for call in _calls(tree)
        if _dotted(call.func).endswith("DockerService")
    )

    assert offenders == [], (
        f"{_key(module)} constructs the container service directly "
        f"({', '.join(offenders)}). A DockerService built here talks to this "
        "machine's Docker with no node in the call, so an operation meant for "
        "a peer runs locally instead. Go through `node_service.service_for`, "
        "which reaches even this machine through its own agent."
    )


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_only_the_named_functions_shell_out(module: Path):
    """Shelling out is how a local operation gets written by accident.

    The allowed list is small and each entry names the function and says what
    it is for. Adding to it is a decision; adding a `subprocess.run` to a
    function that has never had one should not be an accident, not even in a
    module that is excused for a different function.
    """
    offenders = {
        function: calls
        for function, calls in _doers(module, _is_subprocess).items()
        if f"{_key(module)}::{function}" not in MAY_USE_SUBPROCESS
    }
    assert offenders == {}, (
        f"{_key(module)} shells out in {sorted(offenders)} "
        f"({', '.join(sorted(c for calls in offenders.values() for c in calls))}) "
        "and it is not in MAY_USE_SUBPROCESS. If it operates on a node, send it "
        "to that node's agent; if it reads this machine's own hardware, add "
        "`module::function` to the list with the reason."
    )


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_only_the_named_functions_write_to_this_machine(module: Path):
    """Deleting something without naming a node deletes it here only.

    The failure this catches is not a crash — it is an answer. A model removed
    from the control node and reported as removed leaves 26 GB on every other
    Spark, and nothing on the page ever says so again.
    """
    offenders = {
        function: calls
        for function, calls in _doers(module, _is_filesystem_write).items()
        if f"{_key(module)}::{function}" not in MAY_TOUCH_THE_FILESYSTEM
    }
    assert offenders == {}, (
        f"{_key(module)} writes to this machine's filesystem in "
        f"{sorted(offenders)} "
        f"({', '.join(sorted(c for calls in offenders.values() for c in calls))}) "
        "and it is not in MAY_TOUCH_THE_FILESYSTEM. If the path is on a node, "
        "send the operation to that node's agent — `RemoveSnapshot` and "
        "`RemoveImage` already exist. If it is the control plane's own state, "
        "add `module::function` to the list with the reason."
    )


@pytest.mark.parametrize("module", _tool_modules(), ids=_key)
def test_only_the_named_functions_signal_a_process(module: Path):
    """A pid is meaningless without the machine it is on.

    The Monitoring page's kill button was an `os.kill` in this process, so it
    worked on exactly one machine out of however many the operator has, and
    the button on every other node's rows was a lie.
    """
    offenders = {
        function: calls
        for function, calls in _doers(module, _is_signal).items()
        if f"{_key(module)}::{function}" not in MAY_SIGNAL_A_PROCESS
    }
    assert offenders == {}, (
        f"{_key(module)} signals a process on this machine in {sorted(offenders)}. "
        "Processes live on nodes: send it through the node's agent with "
        "`terminate_process`."
    )


def test_the_machine_questions_are_answered_by_the_agent_everywhere():
    """`get_node_stats`, the snapshot ops and `terminate_process` are node ops.

    They are not container operations, so they are not in
    `NODE_SERVICE_METHODS`; the property that matters is that they travel the
    same resolver, so the control node answers them exactly as a peer does.
    Both implementations must have all of them, or one node's monitoring
    panel is a different code path from another's.
    """
    from spark_pulse.agent.sync_service import AgentNodeService
    from spark_pulse.mock.docker import MockDockerService
    from spark_pulse.tools import node_service

    for method in node_service.NODE_MACHINE_METHODS:
        assert callable(
            getattr(AgentNodeService, method, None)
        ), f"the agent-backed service cannot answer {method}"
        assert callable(
            getattr(MockDockerService, method, None)
        ), f"the simulated node cannot answer {method}"


def test_nothing_asks_this_machine_about_its_own_gpu():
    """The monitoring path used to read `nvidia-smi` in this process.

    That is what made the page single-node: three of four Sparks were
    invisible and the visible one was unlabelled. The reading lives in the
    agent now, so no module here may name the tool.
    """
    # The pre-flight *names* nvidia-smi in the sentences it words from the
    # agent's findings (the agent runs it, directly, on the node) — the string
    # is prose, not a local read. It is safe to exempt from this string match
    # because `test_only_the_named_modules_shell_out` already forbids it any
    # `subprocess`/`os.system` of its own, so it cannot run the tool locally
    # even if it holds its name.
    ships_to_the_agent = {"preflight.py"}
    offenders = []
    for module in _tool_modules():
        source = module.read_text(encoding="utf-8")
        shells_out_legitimately = any(
            name.startswith(f"{_key(module)}::") for name in MAY_USE_SUBPROCESS
        )
        if shells_out_legitimately or _key(module) in ships_to_the_agent:
            continue
        for tool in ("nvidia-smi", "free -m", "df -B1"):
            # In a string that is *run*, not in prose about what used to be.
            if f'"{tool}' in source or f"'{tool}" in source:
                offenders.append(f"{_key(module)}: {tool}")

    assert offenders == [], (
        "these modules read this machine's hardware directly: "
        + ", ".join(offenders)
        + ". Ask the node — `GetNodeStats` answers for every one of them, "
        "including this machine."
    )


def test_every_exception_is_one_something_actually_needs():
    """An allowlist with dead entries is a claim nobody checked.

    Each name here is a function that *does* the thing, with a reason. One that
    stopped needing the exception has to leave, or the list stops meaning what
    it says — which is how `system.py` sat in MAY_USE_SUBPROCESS for a release
    after the parsing it needed moved into the agent. Existing is not enough:
    the function must still make the call the list excuses it for.
    """
    modules = {_key(module): module for module in _tool_modules()}
    stale = []
    for group, detect in (
        (MAY_TOUCH_THE_FILESYSTEM, _is_filesystem_write),
        (MAY_SIGNAL_A_PROCESS, _is_signal),
        (MAY_USE_SUBPROCESS, _is_subprocess),
    ):
        doing: dict[str, dict[str, set[str]]] = {}
        for name in group:
            module_key, _, function = name.partition("::")
            if module_key not in modules:
                stale.append(f"{name} (no such module)")
                continue
            if module_key not in doing:
                doing[module_key] = _doers(modules[module_key], detect)
            if function not in doing[module_key]:
                stale.append(f"{name} (no longer does it)")

    # The seam is excused for being the seam: it must still name the service.
    for name in MAY_TOUCH_DOCKER_DIRECTLY:
        if name not in modules:
            stale.append(f"{name} (no such module)")
            continue
        tree = ast.parse(modules[name].read_text(encoding="utf-8"))
        names = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        } | {
            _dotted(call.func).rsplit(".", 1)[-1]
            for call in _calls(tree)
            if _dotted(call.func)
        }
        if not names & {"DockerService", "_get_service"}:
            stale.append(f"{name} (no longer builds or names the container service)")

    assert stale == [], f"these excuses no longer match anything: {sorted(stale)}"


def test_the_node_resolver_has_no_local_branch():
    """`service_for` must not special-case this machine.

    The guarantee every caller relies on is that one function answers for
    every node. A branch here would put the control node back on a second
    implementation, which is what the agent work removed.
    """
    source = (TOOLS / "node_service.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "service_for"
    )

    body = ast.get_source_segment(source, function) or ""

    assert "docker._get_service" not in body
    assert "is_local_address" not in body
    assert "is_self" not in body


def test_rank_services_sends_every_rank_through_the_resolver():
    """Including rank zero of a solo deployment, whose address is empty.

    ``is_local_address("")`` is true — the empty string is in
    ``LOOPBACK_ADDRESSES`` — so the resolver already answers for it. The branch
    that used to intercept it never reached an agent at all.
    """
    source = (TOOLS / "backends" / "docker" / "state.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "rank_services"
    )

    body = ast.get_source_segment(source, function) or ""

    assert "if not address" not in body, (
        "rank_services intercepts the empty address again. That is rank zero "
        "of a solo deployment, and routing it past the resolver is what made "
        "a single-node install a different code path from a cluster."
    )


def test_the_empty_address_is_this_machine():
    """The premise the removed branch was standing on, asserted directly."""
    from spark_pulse.tools import node_service

    assert node_service.is_local_address("") is True
    assert node_service.node_for("").is_self is True


def test_the_model_file_is_resolved_by_asking_the_node_that_will_load_it():
    """Which files a machine holds is that machine's answer, not this one's.

    llama.cpp is the one engine the control plane picks a *file* for, and the
    obvious way to write it is to walk this host's hub cache — which is the
    same mistake `tools.system` made about GPUs: right on a single-node
    install, and quietly wrong on every other node, where it would render a
    path into a snapshot that machine does not have. So the plan asks through
    the node's own service (`ListSnapshot`), and the layout it composes the
    container path from comes from `tools.models`, the allowlisted seam.
    """
    source = (TOOLS / "backends" / "docker" / "planning.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_resolve_model_file"
    )

    body = ast.get_source_segment(source, function) or ""

    assert "list_snapshot" in body, (
        "_resolve_model_file no longer asks the node what it holds. The "
        "answer belongs to the machine that will load the model."
    )
    walks = [
        name
        for name in ("os.listdir", "os.walk", "glob.glob", "iterdir", "rglob")
        if name in body
    ]
    assert walks == [], (
        "_resolve_model_file reads this machine's filesystem "
        f"({', '.join(walks)}). On a two-node deploy that is the wrong disk."
    )


def test_calls_are_charged_to_the_scope_that_runs_them():
    tree = ast.parse(
        "@deco(x())\n"
        "def outer(a=default()):\n"
        "    def inner(b=in_default()):\n"
        "        body()\n"
        "    return inner\n"
    )
    charged = {
        (scope, ast.unparse(call.func)) for scope, call in _calls_by_function(tree)
    }
    assert charged == {
        ("<module>", "deco"),
        ("<module>", "x"),
        ("<module>", "default"),
        ("outer", "in_default"),
        ("outer", "body"),
    }
